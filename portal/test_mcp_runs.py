from contextlib import nullcontext
from datetime import timedelta
from hashlib import sha256
import json
from unittest.mock import patch
from uuid import uuid4, uuid5

from django.db import transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from fastapi.testclient import TestClient

from . import api, jobs
from .models import Audit, Dispatch, Job, MasterImage, MCPTestGrant, PoolSlot, ScreenIncident
from .plays import PlayTrace, safe_plays
from .tests import FAST, STRONG, fixtures, send

ORIGIN = "https://testserver"


class ConfirmationTrace(SimpleTestCase):
    def test_tick_evidence_only_follows_the_sent_four_card_hand(self):
        trace, detail = PlayTrace(0, 0), {}
        hand = ["A", "2", "3", "4"]
        timing = dict(cue_ticks=0, commit_ticks=7, input_start_ms=0, input_ack_ms=120, marker_y=1199)
        sent = dict(sent=True, hand=hand, field=[], enabled=[1, 2, 3, 4], pick=dict(slot=2, rank="2"), reason="rank",
                    **timing)
        ticks = dict(tick_samples=1, tick_min=0, tick_drop_ms=500)
        seen = dict(play="seen_on_field", hand=hand, slot=2, after_ack_ms=500, raw="private", **ticks)
        for event in (seen, dict(seen, play="unverified"), dict(seen, slot=3), dict(seen, hand=hand[::-1])):
            trace.record(detail, sent)
            trace.record(detail, event)
        trace.record(detail, dict(sent, enabled=[], reason="recovery_agent"))
        trace.record(detail, seen)
        rows = safe_plays(detail["plays"])
        self.assertEqual(rows, detail["plays"])
        self.assertEqual([r.get("after_ack_ms") for r in rows], [500, None, None, None, None])
        for row in rows[:2]:
            self.assertEqual({k: row[k] for k in timing | ticks}, timing | ticks)
            self.assertNotIn("raw", row)
        for row in rows[2:]:
            self.assertTrue(ticks.keys().isdisjoint(row))
        self.assertTrue(timing.keys().isdisjoint(rows[-1]))

    def test_hand_motion_only_comes_from_the_timed_input(self):
        trace, detail = PlayTrace(0, 0), {}
        sent = dict(sent=True, hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                    pick=dict(slot=2, rank="2"), reason="rank", input_start_ms=1, input_ack_ms=2, hand_motion=[0, 255])
        trace.record(detail, sent)
        sent["hand_motion"][0] = 7
        trace.record(detail, dict(play="seen_on_field", hand=sent["hand"], slot=2, hand_motion=[1, 2]))
        row = safe_plays(detail["plays"])[0]
        self.assertEqual(row["hand_motion"], [0, 255])
        for bad in ([1], [1, 2, 3], [True, 2], [0, 1.0], [0, 256], [-1, 0], (1, 2)):
            self.assertNotIn("hand_motion", safe_plays([dict(row, hand_motion=bad)])[0])
        for change in (dict(input_ack_ms=0), dict(input_start_ms=None),
                       dict(enabled=[], strategy="recovery_agent", reason="recovery_agent")):
            self.assertNotIn("hand_motion", safe_plays([row | change])[0])

    def test_probe_requires_two_complete_frames_and_an_off_band_marker(self):
        trace, detail = PlayTrace(0, 0), {}
        frame = dict(ticks=None, cpu_only=False, skills=["none", "attack", "heal", "fusion"])
        probe = [frame, dict(frame, ticks=7, cpu_only=True)]
        sent = dict(sent=True, hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                    pick=dict(slot=2, rank="2"), reason="rank", input_start_ms=0, input_ack_ms=120,
                    marker_y=827, marker_probe=probe, commit_ticks=0)
        trace.record(detail, sent)
        row = safe_plays(detail["plays"])[0]
        self.assertEqual((row["marker_probe"], row["commit_ticks"]), (probe, 0))
        self.assertTrue({"cpu_only", "skills"}.isdisjoint(row))
        self.assertEqual(safe_plays([dict(row, marker_y=841)])[0]["marker_probe"], probe)
        for change in (dict(marker_y=828), dict(marker_y=840), dict(marker_y=None), dict(input_ack_ms=-1),
                       dict(marker_probe=[frame]), dict(marker_probe=probe + [frame])):
            self.assertNotIn("marker_probe", safe_plays([row | change])[0])
        for bad in (dict(ticks=True), dict(ticks=8), dict(cpu_only=0), dict(raw="private"),
                    dict(skills=["heal"] * 3), dict(skills=["private"] * 4)):
            self.assertNotIn("marker_probe", safe_plays([dict(row, marker_probe=[frame, frame | bad])])[0])

    def test_marker_after_only_follows_the_probed_hand_until_confirmation(self):
        trace, detail = PlayTrace(0, 0), {}
        frame = dict(ticks=0, cpu_only=True, skills=["none"] * 4)
        sent = dict(sent=True, hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                    pick=dict(slot=2, rank="2"), reason="rank", input_start_ms=0, input_ack_ms=120,
                    marker_y=745, marker_probe=[frame, frame])
        after = [[0, 7], [500, 0]]
        seen = dict(play="seen_on_field", slot=2, hand=sent["hand"], after_ack_ms=500, tick_samples=0, marker_after=after)
        for event in (seen, dict(seen, play="unverified", marker_after=[]), dict(seen, after_ack_ms=499),
                      dict(seen, slot=3), dict(seen, hand=sent["hand"][::-1])):
            trace.record(detail, sent)
            trace.record(detail, event)
        rows = safe_plays(detail["plays"])
        self.assertEqual([r.get("marker_after") for r in rows], [after, [], None, None, None])
        row = rows[0]
        missing = dict(frame, ticks=None)
        for probe in ([frame, missing], [missing, missing]):
            self.assertEqual(safe_plays([dict(row, marker_probe=probe)])[0]["marker_after"], after)
        for probe in (None, [missing], [missing, dict(missing, ticks=False)]):
            self.assertNotIn("marker_after", safe_plays([dict(row, marker_probe=probe)])[0])
        full = [[i * 500, 1] for i in range(21)]
        self.assertEqual(safe_plays([dict(row, after_ack_ms=10000, marker_after=full[1:])])[0]["marker_after"], full[1:])
        for bad in (full, [[0, 1], [499, 2]], [[True, 1]], [[0, False]], [[0, 8]], [[10001, 1]], [[0, 1, 2]]):
            clean = safe_plays([dict(row, marker_after=bad)])[0]
            self.assertNotIn("marker_after", clean)
            self.assertEqual(clean["tick_samples"], 0)

    def test_hand_after_is_independent_of_marker_and_confirmation(self):
        trace, detail = PlayTrace(0, 0), {}
        sent = dict(sent=True, hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                    pick=dict(slot=2, rank="2"), reason="rank", input_start_ms=20, input_ack_ms=100)
        after = [[0, "same", True, False], [500, "other", False, True], [10000, "unknown", None, False]]
        seen = dict(play="seen_on_field", slot=2, hand=sent["hand"], after_ack_ms=10000, tick_samples=0, hand_after=after)
        for event in (seen, dict(seen, play="unverified"), dict(seen, hand_after=[]),
                      dict(seen, after_ack_ms=9999), dict(seen, slot=3), dict(seen, hand=sent["hand"][::-1])):
            trace.record(detail, sent)
            trace.record(detail, event)
        rows = safe_plays(detail["plays"])
        self.assertEqual([r.get("hand_after") for r in rows], [after, after, [], None, None, None])
        for change in (dict(round=2), dict(input_ack_ms=True), dict(outcome="unknown")):
            self.assertNotIn("hand_after", safe_plays([rows[0] | change])[0])
        for bad in (after + [after[0]], [[0, "same", True, False, "raw"]], [[True, "same", True, False]],
                    [[0, "private", True, False]], [[0, "same", 1, False]], [[0, "same", None, 0]],
                    [after[0], [499, "other", False, True]], [[10001, "same", True, False]]):
            clean = safe_plays([dict(rows[0], hand_after=bad)])[0]
            self.assertNotIn("hand_after", clean)
            self.assertEqual(clean["tick_samples"], 0)

    def test_first_return_needs_the_matching_hand_and_bounded_times(self):
        trace, detail = PlayTrace(0, 0), {}
        sent = dict(sent=True, hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                    pick=dict(slot=2, rank="2"), reason="rank", input_start_ms=10, input_ack_ms=80)
        seen = dict(play="seen_on_field", slot=2, hand=sent["hand"], after_ack_ms=900,
                    hand_after=[[100, "unknown", True, False]], first_return_ms=200, last_same_ms=800)
        for event in (seen, dict(seen, slot=3), dict(seen, hand=sent["hand"][::-1])):
            trace.record(detail, sent)
            trace.record(detail, event)
        row, wrong_slot, wrong_hand = safe_plays(detail["plays"])
        self.assertEqual(row["first_return_ms"], 200)
        self.assertEqual(safe_plays([dict(row, first_return_ms=800, after_ack_ms=800)])[0]["first_return_ms"], 800)
        for invalid in (wrong_slot, wrong_hand, dict(row, round=2), dict(row, outcome="unknown"),
                        dict(row, first_return_ms=True), dict(row, first_return_ms=100), dict(row, first_return_ms=801),
                        dict(row, last_same_ms=901), dict(row, after_ack_ms=799), dict(row, hand_after=[]),
                        dict(row, hand_after=[[100, "same", True, False]]), dict(row, hand_after=[[100, "unknown", None, False]]),
                        dict(row, hand_after=[[100, "unknown", True, True]]), dict(row, hand_after=[[100, "unknown", 1, False]])):
            self.assertNotIn("first_return_ms", safe_plays([invalid])[0])
        for key in ("first_return_ms", "hand_after", "last_same_ms", "after_ack_ms", "input_ack_ms"):
            self.assertNotIn("first_return_ms", safe_plays([{k: v for k, v in row.items() if k != key}])[0])

    def test_last_same_and_block_observations_are_bounded_by_the_matching_receipt(self):
        trace, detail = PlayTrace(0, 0), {}
        sent = dict(sent=True, hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                    pick=dict(slot=2, rank="2"), reason="rank", input_start_ms=10, input_ack_ms=80)
        stats = dict(last_same_ms=10000, blocked_ms=200, blocked_same_board=True, blocked_ticks=7)
        seen = dict(play="seen_on_field", slot=2, hand=sent["hand"], after_ack_ms=10000, **stats)
        for event in (seen, dict(seen, hand=sent["hand"][::-1]), dict(seen, slot=3)):
            trace.record(detail, sent)
            trace.record(detail, event)
        row, wrong_hand, wrong_slot = safe_plays(detail["plays"])
        self.assertEqual({k: row[k] for k in stats}, stats)
        for invalid in (wrong_hand, wrong_slot, dict(row, outcome="unknown"), dict(row, input_ack_ms=False),
                        dict(row, after_ack_ms=199), dict(row, last_same_ms=True), dict(row, last_same_ms=10001)):
            self.assertTrue(stats.keys().isdisjoint(safe_plays([invalid])[0]))
        for change in (dict(blocked_ms=True), dict(blocked_ms=-1), dict(blocked_ms=10001),
                       dict(blocked_same_board=1), dict(last_same_ms=199)):
            clean, = safe_plays([row | change])
            self.assertTrue({"blocked_ms", "blocked_same_board", "blocked_ticks"}.isdisjoint(clean))
        for ticks in (True, 8, -1, "7"):
            clean, = safe_plays([dict(row, blocked_ticks=ticks, blocked_same_board=False)])
            self.assertNotIn("blocked_ticks", clean)
            self.assertIs(clean["blocked_same_board"], False)

    def test_invalid_tick_values_do_not_change_the_original_receipt(self):
        old = dict(round=1, seq=1, slot=2, rank="2", hand=["A", "2", "3", "4"], field=[],
                   enabled=[1, 2, 3, 4], strategy="policy", reason="rank", outcome="seen_on_field")
        for bad in (dict(cue_ticks=True, commit_ticks=8), dict(cue_ticks=-1, commit_ticks="7"),
                    dict(input_start_ms=3, input_ack_ms=2), dict(input_start_ms=False, input_ack_ms=1),
                    dict(input_start_ms=0, marker_y=1), dict(input_ack_ms=2, marker_y=1)):
            self.assertEqual(safe_plays([old | bad]), [old])
        timed = dict(old, input_start_ms=0, input_ack_ms=0)
        for ms in (0, 10000):
            seen = dict(timed, after_ack_ms=ms)
            self.assertEqual(safe_plays(safe_plays([seen])), [seen])
        for ms in (-1, 10001, True, 1.0, "1", None):
            self.assertEqual(safe_plays([dict(timed, after_ack_ms=ms)]), [timed])
        self.assertEqual(safe_plays([dict(old, after_ack_ms=500)]), [old])
        self.assertEqual(safe_plays([dict(timed, marker_y=0)])[0]["marker_y"], 0)
        for y in (-1, 1200, True, 1.0, "1"):
            self.assertEqual(safe_plays([dict(timed, marker_y=y)]), [timed])
        zero = dict(timed, tick_samples=0)
        self.assertEqual(safe_plays([dict(zero, tick_min=0, tick_drop_ms=0)]), [zero])
        for bad in (dict(tick_samples=True), dict(tick_samples=-1), dict(tick_samples=2, tick_min=False),
                    dict(tick_samples=2, tick_min=8), dict(tick_samples=2)):
            self.assertEqual(safe_plays([timed | bad]), [timed])
        base = dict(timed, tick_samples=2, tick_min=2)
        for change in (dict(tick_samples=1), dict(commit_ticks=2), dict(outcome="unknown")):
            self.assertNotIn("tick_drop_ms", safe_plays([dict(base | change, tick_drop_ms=10000)])[0])
        for drop in (-1, True, 10001):
            self.assertEqual(safe_plays([dict(base, tick_drop_ms=drop)]), [base])
        self.assertEqual(safe_plays([dict(base, tick_drop_ms=10000)])[0]["tick_drop_ms"], 10000)

    def test_changed_hand_closes_unverified_before_same_slot_is_played_again(self):
        trace, detail = PlayTrace(0, 0), {}
        hand = ["A", "2", "3", "4"]
        sent = dict(sent=True, hand=hand, field=[], enabled=[1, 2, 3, 4], pick=dict(slot=2, rank="2"), reason="rank")
        counts = dict(after_ack_ms=1400, confirmation_attempts=3, max_observation_gap_ms=550,
                      confirmation_stage="field_incomplete", confirmation_stages=[1, 0, 2, 0],
                      same_board_frames=4, changed_board_frames=2, deadline_no_board=False, confirmation_reconnected=False)
        trace.record(detail, sent)
        trace.record(detail, dict(play="unverified", slot=2, hand=hand, reason="hand_changed", **counts))
        trace.record(detail, dict(sent, hand=["A", "5", "3", "4"], pick=dict(slot=2, rank="5")))
        trace.record(detail, dict(play="seen_on_field", slot=2))
        first, second = safe_plays(detail["plays"])
        self.assertEqual([(p["seq"], p["slot"], p["rank"], p["outcome"]) for p in (first, second)],
                         [(1, 2, "2", "unverified"), (2, 2, "5", "seen_on_field")])
        self.assertEqual(first["confirmation_reason"], "hand_changed")
        self.assertEqual({k: first[k] for k in counts}, counts)
        self.assertNotIn("confirmation_reason", second)
        self.assertTrue(counts.keys().isdisjoint(second))

    def test_changed_hand_requires_complete_positive_board_evidence(self):
        row = dict(round=1, seq=1, slot=2, rank="2", hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                   strategy="tactics", reason="rank", outcome="unverified")
        counts = dict(confirmation_reason="hand_changed", after_ack_ms=1400, max_observation_gap_ms=550,
                      confirmation_attempts=0, confirmation_stages=[0, 0, 0, 0], same_board_frames=0,
                      changed_board_frames=1, deadline_no_board=False, confirmation_reconnected=False)
        self.assertEqual(safe_plays([row | counts]), [row | counts])
        for key in counts:
            self.assertEqual(safe_plays([row | {k: v for k, v in counts.items() if k != key}]), [row])
        for bad in (dict(changed_board_frames=0), dict(changed_board_frames=True), dict(deadline_no_board=True),
                    dict(confirmation_stage="slot_not_empty"), dict(confirmation_stages=[0, 0, 1, 0]),
                    dict(confirmation_attempts=1, confirmation_stages=[1, 0, 0, 0], confirmation_stage="field_incomplete")):
            self.assertEqual(safe_plays([row | counts | bad]), [row])

    def test_evidence_requires_the_pending_card_and_preserves_strategy(self):
        trace, detail = PlayTrace(0, 0), {}
        hand = ["A", "2", "3", "4"]
        sent = dict(sent=True, hand=hand, field=[], enabled=[1, 2, 3, 4], pick=dict(slot=2, rank="2"), reason="rank")
        missed = dict(play="unverified", hand=hand, slot=2, reason="timer_elapsed",
                      after_ack_ms=1200, confirmation_attempts=0, max_observation_gap_ms=1200)
        for change in (dict(hand=hand[::-1]), dict(slot=3), dict(play="seen_on_field"), {}):
            trace.record(detail, sent)
            trace.record(detail, dict(missed, **change))
        trace.record(detail, dict(sent, reason="recovery_agent", enabled=[]))
        trace.record(detail, dict(missed, reason="no_confirmation", after_ack_ms=10010))
        rows = safe_plays(detail["plays"])
        self.assertEqual([r.get("confirmation_reason") for r in rows],
                         [None, None, None, "timer_elapsed", "no_confirmation"])
        self.assertEqual((rows[3]["reason"], rows[3]["confirmation_attempts"]), ("rank", 0))
        self.assertEqual(rows[4]["reason"], "recovery_agent")
        for bad in (dict(confirmation_reason="other"), dict(after_ack_ms=True),
                    dict(confirmation_attempts=-1), dict(max_observation_gap_ms=1201)):
            self.assertNotIn("confirmation_reason", safe_plays([dict(rows[3], **bad)])[0])

    def test_confirmation_counts_follow_only_the_unverified_pending_play(self):
        trace, detail = PlayTrace(0, 0), {}
        hand = ["A", "2", "3", "4"]
        sent = dict(sent=True, hand=hand, field=[], enabled=[1, 2, 3, 4], pick=dict(slot=2, rank="2"), reason="rank")
        counts = dict(same_board_frames=8, changed_board_frames=0, confirmation_stages=[1, 0, 2, 0],
                      deadline_no_board=True, confirmation_reconnected=True)
        missed = dict(play="unverified", hand=hand, slot=2, reason="no_confirmation", after_ack_ms=10010,
                      confirmation_attempts=4, max_observation_gap_ms=1200, confirmation_stage="field_incomplete",
                      raw="PRIVATE", **counts)
        for change in (dict(hand=hand[::-1]), dict(slot=3), dict(play="seen_on_field"), {}):
            trace.record(detail, sent)
            trace.record(detail, dict(missed, **change))
        missed["confirmation_stages"][0] = 7
        rows = safe_plays(detail["plays"])
        for row in rows[:3]:
            self.assertTrue(counts.keys().isdisjoint(row))
        self.assertEqual(rows[3]["confirmation_stages"], [1, 0, 2, 0])
        self.assertEqual(rows[3]["confirmation_stage"], "field_incomplete")
        self.assertEqual((rows[3]["same_board_frames"], rows[3]["changed_board_frames"]), (8, 0))
        self.assertIs(rows[3]["deadline_no_board"], True)
        self.assertIs(rows[3]["confirmation_reconnected"], True)
        self.assertNotIn("raw", detail["plays"][3])

    def test_confirmation_counts_preserve_zeroes_and_drop_incomplete_or_invalid_groups_only(self):
        old = dict(round=1, seq=1, slot=2, rank="2", hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                   strategy="tactics", reason="rank", outcome="unverified", confirmation_reason="timer_elapsed",
                   after_ack_ms=1200, confirmation_attempts=0, max_observation_gap_ms=1200)
        zeros = dict(same_board_frames=0, changed_board_frames=0, confirmation_stages=[0, 0, 0, 0],
                     deadline_no_board=False, confirmation_reconnected=False)
        self.assertEqual(safe_plays([old, old | zeros]), [old, old | zeros])
        old = dict(old, confirmation_attempts=3, confirmation_stage="other_hand_unverified")
        valid = dict(zeros, confirmation_stages=[1, 2, 0, 0])
        for key in valid:
            self.assertEqual(safe_plays([old | {k: v for k, v in valid.items() if k != key}]), [old])
        for bad in (dict(same_board_frames=True), dict(changed_board_frames=-1), dict(changed_board_frames=1025),
                    dict(deadline_no_board=0), dict(deadline_no_board=True), dict(confirmation_reconnected=1)):
            self.assertEqual(safe_plays([old | valid | bad]), [old])
        for stages in ([1, 2], [0, 1, 0, 0, 0], [False, 2, 0, 0], [-1, 2, 0, 0], [2, 2, 0, 0],
                       [0, 1, 0, 1], [0, 0, 0, 0], "PRIVATE"):
            self.assertEqual(safe_plays([dict(old | valid, confirmation_stages=stages)]), [old])


@override_settings(CLOUD=True, LOCAL=False, ORIGIN=ORIGIN, ORIGIN_HOST="testserver", PASSWORD_HASHERS=FAST)
class TestRunTransport(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        self.owner.set_password(STRONG)
        self.owner.save()
        self.admin.force_login(self.owner)
        self.token = "drapo_test_" + "a"*86
        self.grant = MCPTestGrant.objects.create(
            user=self.owner, tenant=self.t, digest=sha256(self.token.encode()).hexdigest(),
            auth_hash=self.owner.get_session_auth_hash(), stage_ids=["grass", "stage2"],
            rounds=3, expires=timezone.now()+timedelta(hours=1))
        self.web = self.enterContext(TestClient(api.create_app(), base_url=ORIGIN))
        self.web.headers.update({"Origin": ORIGIN, "Accept": "application/json, text/event-stream"})

    def rpc(self, path="/mcp/test", token=None, name=None, **arguments):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        if name:
            body.update(method="tools/call", params={"name": name, "arguments": arguments})
        return self.web.post(path, headers={"Authorization": "Bearer " + (token or self.token)}, json=body)

    def call(self, name, error=False, **arguments):
        with self.assertLogs("fastapi_mcp.server", "ERROR") if error else nullcontext():
            result = self.rpc(name=name, **arguments).json()["result"]
        self.assertEqual(result.get("isError", False), error, result)
        if not error:
            return json.loads(result["content"][0]["text"])

    def test_separate_permissions_and_revocation(self):
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        self.assertEqual(self.rpc(token=read).status_code, 401)
        self.assertEqual(self.rpc("/mcp").status_code, 401)
        names = {t["name"] for t in self.rpc().json()["result"]["tools"]}
        self.assertEqual(names, {"retry_test_run", "retry_test_scan", "compare_test_home", "scan_test_events", "sync_test_role", "get_test_scope", "start_test_run", "stop_test_run", "get_job_log",
                                 "get_job_screenshot", "replay_test_frame", "get_test_diagnostics", "resolve_interrupted_test_run",
                                 "retry_test_transfer", "verify_test_home", "resume_test_login", "return_test_results"})
        read_tools = self.rpc("/mcp", read).text
        self.assertNotIn("start_test_run", read_tools)
        self.assertNotIn("retry_test_run", read_tools)
        self.assertNotIn("retry_test_transfer", read_tools)
        self.assertNotIn("verify_test_home", read_tools)
        self.assertNotIn("resume_test_login", read_tools)
        self.assertNotIn("return_test_results", read_tools)
        self.assertNotIn("replay_test_frame", read_tools)
        self.assertNotIn("resolve_interrupted_test_run", read_tools)
        self.grant.delete()
        self.assertEqual(self.rpc().status_code, 401)

    def test_home_diagnostics_only_for_granted_paused_jobs(self):
        self.t.provider = "vmos"
        self.t.save()
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                 result="incomplete", detail={"phase": "paused"})
        frame = ScreenIncident.objects.create(job=job, phase="download", screenshot=b"\xff\xd8\xffabc\xff\xd9")
        args = dict(job_id=str(job.pk), incident_id=frame.pk)
        self.call("compare_test_home", error=True, **args)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        self.assertEqual(self.call("compare_test_home", **args), {"evidence": "insufficient"})
        frame.phase = "event_run"
        frame.save()
        self.call("compare_test_home", error=True, **args)

    def test_cloud_diagnostics_are_scoped_and_read_only(self):
        from .models import VisualTransition
        self.t.provider = "vmos"
        self.t.device = None
        self.t.save()
        detail = dict(id="grass", victories=2, done=2, usage={"0": dict(nav_replays=2), "1": dict(calls=1, unpriced=0, micro_usd=12000)})
        job, other = [Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                         detail=detail) for _ in range(2)]
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        frame = ScreenIncident.objects.create(job=job, phase="event_run", screenshot=b"private")
        ScreenIncident.objects.create(job=other, phase="event_run", screenshot=b"private")
        before = VisualTransition.objects.count()
        with patch("portal.dispatch.wake") as wake, patch("drapo.vision_agent.recover") as recover:
            result = self.call("get_test_diagnostics")
            self.assertIn("original_device_unavailable", result["blockers"])
            row, = result["recent"]
            self.assertEqual(row["replay_ids"], [frame.pk])
            self.assertEqual(row["usd_per_win"], .006)
            self.assertEqual(row["first_round"], {"micro_usd": 12000, "unpriced": 0})
            job.detail["usage"]["1"]["unpriced"] = 1
            job.save()
            unpriced = self.call("get_test_diagnostics")["recent"][0]
            self.assertIsNone(unpriced["usd_per_win"])
            self.assertNotIn("micro_usd", unpriced["first_round"])
            self.assertNotIn("private", str(result))
            self.assertNotIn(str(other.pk), str(result))
            self.assertEqual(VisualTransition.objects.count(), before)
            wake.assert_not_called()
            recover.assert_not_called()

    def test_last_stamina_requires_role_sync_and_a_dated_device_observation(self):
        reading = dict(value=0, source="device", at="2026-12-27T16:00:00+00:00", beforeBattle=True)
        self.t.profile = dict(stp=reading, private="hidden")
        self.t.save()
        self.grant.sync_role = False
        self.grant.save()
        self.assertNotIn("last_stamina", self.call("get_test_diagnostics"))
        self.grant.sync_role = True
        self.grant.save()
        self.assertEqual(self.call("get_test_diagnostics")["last_stamina"],
                         dict(value=0, observed_at=reading["at"], before_battle=True))
        for field in [dict(value=True), dict(value=-1), dict(source="manual"), dict(at="bad"),
                      dict(at="2026-12-27T16:00:00"), dict(beforeBattle="false")]:
            self.t.profile = dict(stp={**reading, **field})
            self.t.save()
            self.assertNotIn("last_stamina", self.call("get_test_diagnostics"))

    def test_only_account_wide_scanners_see_catalogue_counts(self):
        self.t.activities = dict(observations=[dict(title="secret", levels=[{}, {}]), dict(levels=[])],
                                 complete=True, scanCache=dict(pages={"private": [], "other": [{}]}))
        self.t.save()
        for all_stages, scan_events in [(True, False), (False, True), (True, True)]:
            self.grant.all_stages, self.grant.scan_events = all_stages, scan_events
            self.grant.save()
            info = self.call("get_test_diagnostics")["coverage"]
            self.assertEqual(info, dict(titles=2, titles_without_tiers=1, listed_without_tiers=1, tiers=2, partial_titles=0, exploring=False,
                                       reported_tiers=2, unreviewed_tiers=0, reached_home=True, cached_pages=2, empty_pages=1)
                             if all_stages and scan_events else {})
        self.t.activities = dict(observations=[dict(title="old", levels=[dict(name="A"), dict(name="B")]),
                                              dict(title="other", levels=[dict(name="A")])],
                                 exploring=[["old", None, ["A", "A"]], ["other", None, []]])
        self.t.save()
        info = self.call("get_test_diagnostics")["coverage"]
        self.assertEqual((info["tiers"], info["reported_tiers"], info["unreviewed_tiers"]), (3, 1, 2))
        self.assertEqual(info["partial_titles"], 1)
        self.assertEqual((info["titles_without_tiers"], info["listed_without_tiers"]), (0, 1))

    def test_evidence_uses_scope_history_before_worker_filter_and_counts_unsuccessful_costs(self):
        event = "scan-" + "c"*24
        keys = []

        def add(action="run", result="success", **detail):
            job = Job.objects.create(tenant=self.t, actor=self.owner, action=action, active=False, result=result,
                                     detail=detail, created=timezone.now()+timedelta(seconds=len(keys)))
            keys.append(str(job.pk))

        add(id=event, victories=2, worker_version="a"*64, usage={
            "0": dict(calls=1, unpriced=0, micro_usd=1000),
            "1": dict(calls=1, navigation=1, transfer_replays=2, transfer_success=2, unpriced=0, micro_usd=12000),
            "2": dict(nav_replays=4)})
        add(id=event, result="error", victories=0, worker_version="b"*64,
            usage={"1": dict(calls=1, navigation=1, unpriced=0, micro_usd=3000)})
        add(id="grass", victories=1, worker_version="b"*64,
            usage={"1": dict(calls=2, micro_usd=7000, unpriced=1)})
        add(action="events", scanStage="done", scanPartial=True, worker_version="b"*64)
        self.grant.job_ids = keys.copy()
        self.grant.all_stages = self.grant.scan_events = True
        self.grant.save()
        add(id=event, victories=90, worker_version="d"*64)
        full = self.call("get_test_diagnostics", evidence="grant")["evidence"]
        self.assertEqual(full["worker_count"], 2)
        special = full["special"]
        self.assertEqual((special["jobs"], special["successful_jobs"], special["victories"]), (2, 1, 2))
        self.assertEqual((special["known_micro_usd"], special["setup_micro_usd"], special["usd_per_win"]),
                         (16000, 1000, .008))
        self.assertEqual((special["first"]["rows"], special["first"]["transfer_success"]), (1, 2))
        self.assertEqual((special["later"]["rows"], special["later"]["known_micro_usd"]), (2, 3000))
        self.assertIsNone(full["ordinary"]["usd_per_win"])
        self.assertEqual(full["ordinary"]["unpriced"], 1)
        self.assertEqual((full["scans"]["partial"], full["scans"]["incomplete_cost_jobs"]), (1, 1))
        latest = self.call("get_test_diagnostics", evidence="latest")["evidence"]
        self.assertEqual(latest["selected_worker"], "b"*64)
        self.assertEqual(latest["special"]["later"]["rows"], 1)
        self.assertNotIn("first", latest["special"])
        self.assertNotIn(event, str(full))
        self.assertTrue(self.rpc(name="get_test_diagnostics", evidence="unknown").json()["result"]["isError"])

    def test_scan_costs_are_setup_only_and_do_not_add_to_the_job_bill(self):
        from drapo.trial import SCAN_COST_KEYS
        from .screen_log import ScreenLog

        job = Job.objects.create(tenant=self.t, actor=self.owner, action="events", result="incomplete", active=False)
        self.grant.job_ids = [str(job.pk)]
        self.grant.scan_events = self.grant.all_stages = True
        self.grant.save()
        meter = ScreenLog(job.pk, job.execution)
        meter.usage["0"] = dict(calls=6, unpriced=1, micro_usd=110)
        self.assertTrue(set(SCAN_COST_KEYS).isdisjoint(meter.snapshot()["0"]))
        meter.counts.update(scan_new_calls=1, scan_new_micro_usd=30, scan_repeat_calls=1, scan_repeat_unpriced=1,
                            scan_action_calls=2, scan_action_micro_usd=44, scan_candidates=1,
                            scan_same_calls=1, scan_same_micro_usd=20)
        expected = dict.fromkeys(SCAN_COST_KEYS, 0) | meter.counts
        meter.start_round(1)
        usage = meter.snapshot()
        self.assertTrue(expected.keys().isdisjoint(usage["1"]))
        setup = dict(usage["0"], scan_private="hidden")
        job.detail = dict(usage={"0": setup})
        job.save()
        result = self.call("get_job_log", job_id=str(job.pk))
        self.assertEqual({k: result["usage"]["0"][k] for k in expected}, expected)
        self.assertNotIn("scan_private", result["usage"]["0"])
        self.assertTrue(expected.keys().isdisjoint(result["usage_total"]))
        self.assertEqual([result["usage_total"][k] for k in ("calls", "unpriced", "micro_usd")], [6, 1, 110])
        for invalid in (dict(scan_action_calls=True), dict(scan_repeat_micro_usd=1), dict(scan_other_calls=3),
                        dict(scan_candidates=True), dict(scan_candidates=0), dict(scan_candidates=3),
                        dict(scan_changed_calls=2), dict(scan_same_micro_usd=45), dict(scan_new_micro_usd=2**31)):
            job.detail = dict(usage={"0": setup | invalid})
            job.save()
            result = self.call("get_job_log", job_id=str(job.pk))
            self.assertTrue(expected.keys().isdisjoint(result["usage"]["0"]))
            self.assertEqual(result["usage_total"]["micro_usd"], 110)

    def test_jev_usage_keeps_setup_and_failed_calls_separate_from_gemini(self):
        setup = dict(jev_calls=8, jev_unpriced=0, jev_nano_usd=723681)
        zero = dict.fromkeys(setup, 0)
        retry = dict(jev_calls=2, jev_unpriced=1, jev_nano_usd=3_000_000_000)
        for i, (action, result, usage) in enumerate((
            ("run", "success", {"0": setup, "1": dict(zero, calls=1, unpriced=0, micro_usd=17)}),
            ("run", "incomplete", {"1": dict(retry, nav_replays=1)}),
            ("events", "error", {"0": setup}),
        )):
            job = Job.objects.create(tenant=self.t, actor=self.owner, action=action, result=result, active=False,
                                     detail=dict(id="grass", usage=usage, victories=int(i == 0)),
                                     created=timezone.now()+timedelta(seconds=i))
            self.grant.job_ids.append(str(job.pk))
        self.grant.scan_events = self.grant.all_stages = True
        self.grant.save()
        log = self.call("get_job_log", job_id=self.grant.job_ids[0])
        self.assertEqual(log["usage"]["0"], setup)
        self.assertEqual({k: log["usage_total"][k] for k in setup}, setup)
        self.assertEqual(log["usage_total"]["calls"], 1)
        report = self.call("get_test_diagnostics", evidence="grant")["evidence"]
        group = report["ordinary"]
        self.assertEqual((group["known_micro_usd"], group["calls"], group["unpriced"]), (17, 1, 0))
        self.assertEqual((group["jev_calls"], group["jev_unpriced"], group["jev_nano_usd"]), (10, 1, 3_000_723_681))
        for row, expected in ((group["first"], zero), (group["later"], retry), (report["scans"], setup)):
            self.assertEqual({k: row[k] for k in setup}, expected)

    def test_jev_totals_do_not_default_missing_or_invalid_measurements_to_zero(self):
        from .pool import LOST

        valid = dict(jev_calls=1, jev_unpriced=0, jev_nano_usd=1)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="error")
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        for bad in ({}, dict(jev_calls=0), dict(valid, jev_unpriced=True), dict(valid, jev_unpriced=2),
                    dict(valid, jev_nano_usd=-1), dict(valid, jev_nano_usd=2**53), dict(valid, jev_calls=2**31)):
            with self.subTest(bad=bad):
                job.detail = dict(id="grass", usage={"0": valid, "1": dict(bad, calls=1), "2": valid})
                job.save()
                log = self.call("get_job_log", job_id=str(job.pk))
                self.assertTrue(valid.keys().isdisjoint(log["usage"]["1"]))
                self.assertTrue(valid.keys().isdisjoint(log["usage_total"]))
        job.detail["usage"] = {"1": valid, "2": dict(valid, jev_nano_usd=2**53-1)}
        job.save()
        log = self.call("get_job_log", job_id=str(job.pk))
        self.assertEqual(log["usage"]["2"]["jev_nano_usd"], 2**53-1)
        self.assertTrue(valid.keys().isdisjoint(log["usage_total"]))
        job.detail.update(phase="paused", message=LOST, usage={"1": dict(valid, calls=1)})
        job.save()
        log = self.call("get_job_log", job_id=str(job.pk))
        group = self.call("get_test_diagnostics", evidence="grant")["evidence"]["ordinary"]
        for row in (log["usage"]["1"], log["usage_total"], group, group["first"]):
            self.assertTrue(valid.keys().isdisjoint(row))

    def test_optional_frame_check_is_scoped_and_does_not_return_pixels(self):
        import cv2 as cv
        import numpy as np
        jobs = [Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                   detail={"id": "grass"}) for _ in range(2)]
        self.grant.job_ids = [str(jobs[0].pk)]
        self.grant.save()
        image = np.zeros((1200, 540, 3), np.uint8)
        image[:190] = 200
        image[1060:] = 215
        for y, phase in [(1190, "event_run"), (580, "event_run"), (700, "results")]:
            image[y:y+5, 50:400] = 18
            raw = cv.imencode(".jpg", image)[1].tobytes()
            ScreenIncident.objects.create(job=jobs[0], phase=phase, screenshot=raw)
        args = {"job_id": str(jobs[0].pk)}
        self.assertNotIn("black_playfield", self.call("get_job_log", **args)["incidents"][0])
        with patch("portal.vmos_panels.seen", return_value=False) as seen:
            rows = self.call("get_job_log", inspect_frames=True, **args)["incidents"]
            seen.assert_called_once()
        self.assertIs(rows[0]["clear_seen"], False)
        self.assertNotIn("clear_seen", rows[1])
        self.assertNotIn("clear_seen", self.call("get_job_log", **args)["incidents"][0])
        with patch("portal.vmos_panels.seen", side_effect=ValueError):
            self.assertNotIn("clear_seen", self.call("get_job_log", inspect_frames=True, **args)["incidents"][0])
        self.assertEqual([r["black_playfield"] for r in rows], [False, False, True])
        self.assertTrue(all(r["cpu_seats"] == 0 and r["sp_label"] < .9 for r in rows))
        self.assertNotIn("screenshot", str(rows))
        jobs[0].active = True
        jobs[0].save()
        with patch("portal.vmos_panels.seen") as seen:
            self.assertNotIn("clear_seen", self.call("get_job_log", inspect_frames=True, **args)["incidents"][0])
            seen.assert_not_called()
        jobs[0].active = False
        jobs[0].detail["usage"] = {"1": dict(clear_samples=7, clear_hits=2, clear_segments_hit=1, clear_gaps=1,
                                             clear_gap_samples=3, clear_gap_hits=1,
                                             clear_before_gap=1, clear_before_play=0, clear_errors=0,
                                             nav_next_changed=1, nav_next_identity=2, nav_next_hud=3,
                                             entry_extended=6, entry_extended_hands=3,
                                             entry_extended_resumed=2, entry_extended_expiries=1,
                                             deal_reset=3, deal_sent=2, deal_verified=1,
                                             transition_deferred=1, transition_settled=1, transition_expired=0)}
        jobs[0].save()
        totals = self.call("get_job_log", **args)["usage_total"]
        for key, value in jobs[0].detail["usage"]["1"].items():
            self.assertEqual(totals[key], value)
        self.assertEqual(totals["micro_usd"], 0)
        sample = dict(first_board_samples=1, first_observed_ms=59, first_board_elapsed_ms=72,
                      first_next_ms=122, first_ready=1, first_sent=0)
        jobs[0].detail["usage"]["1"].update(sample)
        jobs[0].save()
        row = self.call("get_job_log", **args)["usage"]["1"]
        self.assertEqual({key: row[key] for key in sample}, sample)
        jobs[0].detail["usage"]["1"]["first_board_samples"] = 2
        jobs[0].save()
        self.assertTrue(sample.keys().isdisjoint(self.call("get_job_log", **args)["usage"]["1"]))
        with patch("portal.vmos_hud.read_stats", return_value=dict(stp=54, capacity=244, stones=1)):
            self.grant.sync_role = False
            self.grant.save()
            self.assertNotIn("retained_stp", self.call("get_job_log", inspect_frames=True, **args)["incidents"][0])
            self.grant.sync_role = True
            self.grant.save()
            row = self.call("get_job_log", inspect_frames=True, **args)["incidents"][0]
            self.assertEqual(row["retained_stp"], dict(value=54, maximum=244))
            self.assertNotIn("retained_stp", self.call("get_job_log", **args)["incidents"][0])
        self.call("get_job_log", job_id=str(jobs[1].pk), inspect_frames=True, error=True)

    def test_metadata_keeps_scoped_receipts_without_selecting_images(self):
        import cv2 as cv
        import numpy as np
        from django.db.backends.utils import CursorWrapper
        from .screen_log import IMAGE_TTL

        play = dict(round=1, seq=1, hand=["A", "2", "3", "4"], field=[], enabled=[1, 2, 3, 4],
                    slot=2, rank="2", strategy="policy", reason="rank", outcome="seen_on_field",
                    input_start_ms=10, input_ack_ms=120, after_ack_ms=500, hand_motion=[255, 0])
        tap = dict(round=1, seq=2, count=1, frame=8, x=350, y=480, source="model", target="$difficulty")
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                 detail=dict(id="grass", count=1, plays=[play]))
        raw = cv.imencode(".jpg", np.zeros((1200, 540, 3), np.uint8))[1].tobytes()
        job.screen_incidents.create(phase="selection", decisions=[tap], screenshot=raw)
        job.screen_incidents.create(phase="event_run", screenshot=raw, created=timezone.now() - IMAGE_TTL)
        args = dict(job_id=str(job.pk), metadata_only=True)
        self.call("get_job_log", inspect_frames=True, error=True, **args)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        plain = self.call("get_job_log", **args)
        self.assertNotIn("plays", plain)
        self.assertEqual([r["phase"] for r in plain["incidents"]], ["event_run"])
        queries, execute = [], CursorWrapper.execute

        def capture(cursor, sql, *params, **kwargs):
            if ScreenIncident._meta.db_table in sql:
                queries.append(sql)
            return execute(cursor, sql, *params, **kwargs)

        with patch.object(CursorWrapper, "execute", capture):
            full = self.call("get_job_log", job_id=str(job.pk), inspect_frames=True)
            blob = r'(?i)"screenshot"(?:\s+AS\s+"[^"]+")?\s*(?:,|FROM\b)'
            self.assertRegex(" ".join(queries), blob)
            queries.clear()
            data = self.call("get_job_log", inspect_frames=True, **args)
        self.assertTrue(queries)
        self.assertNotRegex(" ".join(queries), blob)
        self.assertEqual(data["plays"], [play])
        self.assertIn("black_playfield", full["incidents"][1])
        self.assertNotIn("black_playfield", data["incidents"][1])
        for row, inspected in zip(data["incidents"], full["incidents"], strict=True):
            self.assertEqual(row, {k: inspected[k] for k in row})
        self.assertEqual([r["has_image"] for r in data["incidents"]], [False, True])
        self.assertEqual(data["incidents"][1]["selections"], [tap])
        job.action = "events"
        job.save()
        self.grant.all_stages = self.grant.scan_events = True
        self.grant.save()
        with patch("portal.replay_frame.scan_sources") as sources:
            self.assertEqual(self.call("get_job_log", inspect_frames=True, **args)["action"], "events")
            sources.assert_not_called()

    def test_battle_indicators_require_a_common_seat_band(self):
        import numpy as np
        from drapo.skills import SEATS, SkillReader
        reader = SkillReader()
        image = np.zeros((1200, 540, 3), np.uint8)
        h, w = reader.cpu.shape
        for x, shift in zip(SEATS, (-21, -21, 23, 23)):
            top, left = 834-70+shift-h//2, x-w//2
            image[top:top+h, left:left+w] = reader.cpu[:, :, None]
        self.assertEqual(reader.battle_indicators(image)["cpu_seats"], 2)
        h, w = reader.sp.shape
        top, left = 46+9-h//2, 468-w//2
        image[top:top+h, left:left+w] = reader.sp[:, :, None]
        self.assertGreaterEqual(reader.battle_indicators(image)["sp_label"], .90)

    def test_tier_stability_only_uses_one_later_model_selection_from_the_same_completed_trial(self):
        from .mcp_server import _tier_followup

        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="success",
                                 detail={"id": "trial", "count": 1, "done": 1})
        frames = job.screen_incidents
        observed = timezone.now() - timedelta(minutes=1)
        cue = frames.create(phase="event_run", created=observed, attempts=1,
                            decisions=[dict(called=True, action="tap", outcome="proposed")])
        jpeg = b"\xff\xd8\xffretained\xff\xd9"
        receipt = dict(target="$difficulty", source="model", count=1, round=1, x=400, y=540, frame=53, seq=2)
        after = observed + timedelta(seconds=9)
        row = frames.create(phase="selection", created=after, decisions=[receipt], screenshot=jpeg)

        def compare():
            return _tier_followup(frames, job, "trial", cue.pk, observed)

        self.assertEqual(compare(), jpeg)
        self.assertIsNone(_tier_followup(frames, job, "other", cue.pk, observed))
        self.assertIsNone(_tier_followup(frames, job, "trial", row.pk, after))
        for change in (dict(created=observed), dict(created=observed+timedelta(seconds=21)),
                       dict(decisions=[dict(receipt, source="replay")]), dict(decisions=[dict(receipt, count=2)]),
                       dict(screenshot=None)):
            frames.filter(pk=row.pk).update(**change)
            self.assertIsNone(compare())
            row.save()
        frames.filter(pk=cue.pk).update(attempts=2)
        self.assertIsNone(compare())
        cue.save()
        self.assertEqual(compare(), jpeg)
        frames.create(phase="selection", created=after, decisions=[receipt], screenshot=jpeg)
        self.assertIsNone(compare())

    def tier_inspection(self):
        import cv2 as cv
        import numpy as np

        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="incomplete",
                                 created=timezone.now()-timedelta(days=9), detail=dict(id="retired", count=1))
        receipt = dict(target="$difficulty", source="replay", count=1, round=1, frame=53, seq=2, x=400, y=540)
        image = np.full((1200, 540, 3), (12, 80, 144), np.uint8)
        frame = job.screen_incidents.create(phase="selection", decisions=[receipt],
                                            screenshot=cv.imencode(".jpg", image)[1].tobytes())
        job.save()
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        return job, frame, dict(job_id=str(job.pk), incident_id=frame.pk, inspect_tiers=True)

    def template_inspection(self):
        from drapo.quests import Quest
        from drapo.vision_agent import MODEL

        self.t.provider = "vmos"
        self.t.save()
        stage = "scan-" + "1"*24
        quest = Quest(stage, "event", "event", 0, vmos_event=True, scanned=True)
        self.enterContext(patch("portal.mcp_server.catalogue_for", return_value={stage: quest}))
        start = timezone.now() - timedelta(minutes=2)
        detail = dict(id=stage, count=1, done=1, reuse_truncated=False)
        teacher, student = [Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                               result="success", created=start + timedelta(minutes=i), detail=detail)
                            for i in range(2)]
        teacher.updated = start + timedelta(seconds=40)
        Job.objects.filter(pk=teacher.pk).update(updated=teacher.updated)
        self.grant.all_stages = self.grant.sync_role = self.grant.scan_events = True
        self.grant.job_ids = [str(teacher.pk), str(student.pk)]
        self.grant.save()
        common = dict(action="tap", frame_ids=[732], frame_ages_ms=[0])
        model = dict(common, model=MODEL, outcome="proposed", called=True, target_box_supplied=True,
                     timestamp=(start + timedelta(seconds=14)).isoformat())
        ack = dict(common, model="local", outcome="acknowledged", called=False, template_source="model",
                   timestamp=(start + timedelta(seconds=16)).isoformat())
        proposal = teacher.screen_incidents.create(phase="event_run", attempts=1, decisions=[model, ack],
            created=start + timedelta(seconds=10), screenshot=b"\xff\xd8\xffproposal\xff\xd9")
        tap = dict(target="$difficulty", source="model", count=1, round=1, frame=992, seq=6, x=356, y=629)
        sent = teacher.screen_incidents.create(phase="selection", created=start + timedelta(seconds=15),
            decisions=[tap], screenshot=b"\xff\xd8\xffsent\xff\xd9")
        target = student.screen_incidents.create(phase="event_run", created=start + timedelta(seconds=70),
            screenshot=b"\xff\xd8\xfftarget\xff\xd9")
        args = dict(job_id=str(student.pk), incident_id=target.pk, reference_incident_id=sent.pk, inspect_template=True)
        return args, quest, proposal, sent, target

    def test_template_inspection_pairs_the_earlier_model_and_sent_frames_with_one_student_image(self):
        args, quest, proposal, sent, target = self.template_inspection()
        match = dict(match="same_point", recommendation="same_point")
        expected = dict(retrospective_only=True, template=dict(route="unique", original=match, proposal=match, sent=match))
        with (patch("portal.replay_frame.replay_template", return_value=expected) as replay,
              patch("portal.replay_frame.replay_frame") as ordinary):
            for phase in ("event_run", "selection"):
                ScreenIncident.objects.filter(pk=target.pk).update(phase=phase)
                self.assertEqual(self.call("replay_test_frame", **args), expected)
                replay.assert_called_once_with(target.job, quest, target.screenshot, teacher=sent.job,
                                                tap=sent.decisions[0], proposal=proposal.screenshot, sent=sent.screenshot)
                replay.reset_mock()
            replay.return_value = None
            self.call("replay_test_frame", error=True, **args)
            ordinary.assert_not_called()

    def test_template_tap_accepts_only_complete_earlier_local_replays_before_the_model(self):
        from .mcp_server import _template_tap

        _, _, proposal, sent, _ = self.template_inspection()
        model, ack = proposal.decisions
        prefix = []
        for i in range(3):
            start = proposal.created - timedelta(seconds=6 - 2*i)
            tap = dict(model="local", action="tap", called=False, frame_ids=[500+i], frame_ages_ms=[0])
            prefix.extend([dict(tap, outcome="proposed", reason="memory_hit", timestamp=start.isoformat()),
                           dict(tap, outcome="acknowledged", timestamp=(start + timedelta(seconds=1)).isoformat())])
        proposal.decisions = prefix + [model, ack]
        self.assertEqual(_template_tap(proposal, sent), sent.decisions[0])
        for i, change in ((0, dict(called=0)), (1, dict(called=True)), (0, dict(model=model["model"])),
                          (2, dict(reason="")), (3, dict(action="back")), (3, dict(frame_ids=[500])),
                          (2, dict(timestamp=prefix[1]["timestamp"])), (5, dict(timestamp=proposal.created.isoformat())),
                          (7, dict(called=True))):
            proposal.decisions = prefix + [model, ack]
            proposal.decisions[i] = dict(proposal.decisions[i], **change)
            self.assertIsNone(_template_tap(proposal, sent))
        for rows in (prefix[1:], prefix[2:4]+prefix, [None, None],
                     [dict(d, frame_ids=model["frame_ids"]) for d in prefix[:2]]):
            proposal.decisions = rows + [model, ack]
            self.assertIsNone(_template_tap(proposal, sent))

    def test_template_inspection_rejects_conflicting_options_scope_and_receipts(self):
        args, quest, proposal, sent, target = self.template_inspection()
        model, ack = proposal.decisions
        tap, = sent.decisions
        with patch("portal.replay_frame.replay_template") as replay:
            for key in ("inspect_template", "reference_incident_id"):
                self.call("replay_test_frame", error=True, **{k: v for k, v in args.items() if k != key})
            for change in (dict(inspect_tiers=True), dict(inspect_outcome=True), dict(compare_stage_id=quest.key),
                           dict(incident_id=sent.pk), dict(reference_incident_id=target.pk)):
                self.call("replay_test_frame", error=True, **(args | change))
            invalid = self.rpc(name="replay_test_frame", **dict(args, inspect_template=1))
            self.assertTrue(invalid.json()["result"]["isError"])
            for item, changes in (
                (self.grant, [dict(sync_role=False), dict(job_ids=[str(target.job_id)])]),
                (target.job, [dict(active=True), dict(detail=dict(target.job.detail, count=2))]),
                (target, [dict(phase="results"), dict(created=sent.created), dict(screenshot=None)]),
                (sent.job, [dict(updated=target.job.created), dict(detail=dict(sent.job.detail, id="other")),
                            dict(detail=dict(sent.job.detail, reuse_truncated=True))]),
                (sent, [dict(decisions=[dict(tap, source="replay")]), dict(decisions=[dict(tap, count=2)]),
                        dict(created=proposal.created), dict(screenshot=None)]),
                (proposal, [dict(created=sent.created-timedelta(seconds=21)), dict(attempts=2), dict(screenshot=None),
                            dict(decisions=[model]), dict(decisions=[dict(model, target_box_supplied=False), ack]),
                            dict(decisions=[model, dict(ack, template_source="inferred")]),
                            dict(decisions=[model, dict(ack, frame_ids=[733])]),
                            dict(decisions=[model, dict(ack, timestamp=model["timestamp"])])]),
            ):
                rows = type(item).objects.filter(pk=item.pk)
                for change in changes:
                    with self.subTest(item=type(item).__name__, fields=change.keys()):
                        rows.update(**change)
                        self.call("replay_test_frame", error=True, **args)
                        rows.update(**{k: getattr(item, k) for k in change})
            sent.job.screen_incidents.create(phase="event_run", created=proposal.created, decisions=proposal.decisions)
            self.call("replay_test_frame", error=True, **args)
            replay.assert_not_called()

    def test_tier_inspection_uses_only_the_retained_selection_and_its_original_point(self):
        job, frame, args = self.tier_inspection()
        receipt, = frame.decisions
        frame.decisions.append(dict(receipt, target="row_context"))
        frame.save()
        tiers = [dict(row=1, stp=0, clears=0, selected=False), dict(row=2, stp=9999, clears=999999, selected=True)]
        with (patch("portal.tier_rule.inspect_tier_counts", return_value=tiers) as inspect,
              patch("portal.mcp_server.catalogue_for") as catalogue, patch("portal.replay_frame.replay_frame") as replay):
            result = self.call("replay_test_frame", **args)
            self.assertEqual(result, dict(retrospective_only=True, tiers=tiers))
            inspect.assert_called_once()
            image, point = inspect.call_args.args
            self.assertEqual((image.shape, point), ((1200, 540, 3), (400, 540)))
            self.assertLess(image[0, 0, 0], image[0, 0, 2])
            for unreadable in ([], [dict(row=1, stp=None, clears=None, selected=None)]):
                inspect.return_value = unreadable
                self.assertEqual(self.call("replay_test_frame", **args), dict(retrospective_only=True, tiers=unreadable))
            catalogue.assert_not_called()
            replay.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.detail, dict(id="retired", count=1))
        self.assertEqual(job.screen_incidents.get().decisions, frame.decisions)

    def test_tier_identity_uses_only_the_granted_jobs_current_catalogue_target_and_ack(self):
        from drapo.quests import CATALOGUE
        from scripts import dorapo_harness
        from .tier_rule import TIER_IDENTITY_REASONS_BY_STATE

        self.assertEqual(dorapo_harness.TIER_IDENTITY_REASONS_BY_STATE, TIER_IDENTITY_REASONS_BY_STATE)
        job, frame, args = self.tier_inspection()
        args["inspect_tier_identity"] = True
        with (patch("portal.tier_rule.inspect_tier_identity", return_value="matched") as identify,
              patch("portal.tier_rule.inspect_tier_counts") as counts,
              patch("portal.mcp_server.catalogue_for", return_value={}) as catalogue):
            self.call("replay_test_frame", error=True, **args)
            catalogue.assert_not_called()
            job.detail["id"] = "grass"
            job.save()
            self.call("replay_test_frame", error=True, **args)
            catalogue.assert_called_once_with(self.t)
            catalogue.return_value = CATALOGUE
            for change in (dict(inspect_tiers=False), dict(inspect_template=True), dict(inspect_outcome=True),
                           dict(compare_stage_id="scan-" + "a"*24), dict(reference_incident_id=frame.pk)):
                self.call("replay_test_frame", error=True, **(args | change))
            self.assertTrue(self.rpc(name="replay_test_frame", **dict(args, inspect_tier_identity=1)).json()["result"]["isError"])
            ScreenIncident.objects.filter(pk=frame.pk).update(decisions=frame.decisions*2)
            self.call("replay_test_frame", error=True, **args)
            ScreenIncident.objects.filter(pk=frame.pk).update(decisions=frame.decisions)
            identify.assert_not_called()
            self.assertEqual(self.call("replay_test_frame", **args), dict(retrospective_only=True, tier_identity="matched"))
            tenant, quest, image, point = identify.call_args.args
            self.assertEqual((tenant, quest, image.shape, point), (self.t, CATALOGUE["grass"], (1200, 540, 3), (400, 540)))
            identify.return_value = "private"
            self.call("replay_test_frame", error=True, **args)

            def result(*inputs, diagnostics):
                diagnostics.update(reason)
                return "unreadable"

            identify.side_effect = result
            reason = dict(tier_identity_reason="title_bounds")
            self.assertEqual(self.call("replay_test_frame", **args),
                             dict(retrospective_only=True, tier_identity="unreadable", **reason))
            for reason in (dict(tier_identity_reason="private"), dict(tier_identity_reason="duplicate"),
                           dict(tier_identity_reason="role", text="private")):
                self.call("replay_test_frame", error=True, **args)
            counts.assert_not_called()

    def test_tier_reference_requires_two_granted_ordered_selections_for_the_same_target(self):
        from scripts import dorapo_harness
        from .tier_rule import TIER_ISSUES

        self.assertEqual(dorapo_harness.TIER_ISSUES, frozenset(TIER_ISSUES))
        prior, old, _ = self.tier_inspection()
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                 created=timezone.now(), result="incomplete", detail=prior.detail)
        frame = job.screen_incidents.create(phase="selection", decisions=[dict(old.decisions[0], x=401)],
                                            screenshot=old.screenshot)
        job.save()
        args = dict(job_id=str(job.pk), incident_id=frame.pk, inspect_tiers=True, reference_incident_id=old.pk)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        with patch("portal.tier_rule.tier_retrospective") as compare:
            self.call("replay_test_frame", error=True, **args)
            self.grant.job_ids.append(str(prior.pk))
            self.grant.save()
            self.call("replay_test_frame", error=True, **dict(args, job_id=str(prior.pk), incident_id=old.pk,
                                                             reference_incident_id=frame.pk))
            for change in (dict(detail=dict(id="different", count=1)), dict(detail=dict(prior.detail, count=2)),
                           dict(active=True), dict(updated=job.created)):
                Job.objects.filter(pk=prior.pk).update(**change)
                self.call("replay_test_frame", error=True, **args)
                Job.objects.filter(pk=prior.pk).update(detail=prior.detail, active=False, updated=prior.updated)
            ScreenIncident.objects.filter(pk=old.pk).update(decisions=old.decisions*2)
            self.call("replay_test_frame", error=True, **args)
            ScreenIncident.objects.filter(pk=old.pk).update(decisions=old.decisions)
            compare.assert_not_called()
            compare.return_value = "advanced"
            self.assertEqual(self.call("replay_test_frame", **args), dict(retrospective_only=True, tier_change="advanced"))
            compare.assert_called_once()
            before, point, after, current = compare.call_args.args
            self.assertIsNot(before, after)
            self.assertEqual((point, current), ((400, 540), (401, 540)))
            compare.return_value = "private"
            self.call("replay_test_frame", error=True, **args)
            profile = dict(issues=[], unaligned="conflict", unaligned_issues=["header_strokes", "price_ink_correlation"])

            def comparison(*images, diagnostics):
                diagnostics.update(profile)
                return "advanced"

            compare.side_effect = comparison
            self.assertEqual(self.call("replay_test_frame", **args),
                             dict(retrospective_only=True, tier_change="advanced", **profile))
            for change in (dict(unaligned="private"), dict(issues=["count_ocr", "count_ocr"]),
                           dict(issues=["target_delta", "geometry"]), dict(unaligned_issues=["private"]),
                           dict(issues=[42]), dict(jpeg="private")):
                profile = dict(issues=[], unaligned="unchanged", unaligned_issues=[]) | change
                self.call("replay_test_frame", error=True, **args)
        job.refresh_from_db()
        self.assertEqual(job.detail, prior.detail)

    def test_tier_inspection_uses_the_difficulty_receipt_when_row_context_is_separate(self):
        job, frame, args = self.tier_inspection()
        tap, = frame.decisions
        context = job.screen_incidents.create(phase="selection", created=frame.created,
                                              decisions=[dict(tap, target="row_context", frame=40, seq=1, x=250)],
                                              screenshot=frame.screenshot)
        frame.decisions = [dict(tap, source="rule", source_key="a"*32, reference_id=7)]
        frame.save()
        with patch("portal.tier_rule.inspect_tier_counts", return_value=[]) as inspect:
            self.call("replay_test_frame", error=True, **dict(args, incident_id=context.pk))
            self.assertEqual(self.call("replay_test_frame", **args), dict(retrospective_only=True, tiers=[]))
            inspect.assert_called_once()
            self.assertEqual(inspect.call_args.args[1], (400, 540))

    def test_tier_inspection_rejects_conflicting_options_unscoped_jobs_and_expired_or_unreadable_frames(self):
        import cv2 as cv
        import numpy as np

        job, frame, args = self.tier_inspection()
        other = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, detail=job.detail)
        stray = other.screen_incidents.create(phase="selection", decisions=frame.decisions, screenshot=frame.screenshot)
        other.save()
        wrong_size = cv.imencode(".jpg", np.zeros((540, 1200, 3), np.uint8))[1].tobytes()
        with patch("portal.tier_rule.inspect_tier_counts") as inspect:
            for change in (dict(inspect_outcome=True), dict(compare_stage_id="scan-" + "a"*24),
                           dict(reference_incident_id=frame.pk), dict(incident_id=stray.pk),
                           dict(job_id=str(other.pk), incident_id=stray.pk)):
                self.call("replay_test_frame", error=True, **(args | change))
            invalid = self.rpc(name="replay_test_frame", **dict(args, inspect_tiers=1))
            self.assertTrue(invalid.json()["result"]["isError"])
            for change in (dict(phase="event_run"), dict(screenshot=None), dict(screenshot=wrong_size),
                           dict(screenshot=b"\xff\xd8\xffbroken\xff\xd9"), dict(created=timezone.now()-timedelta(days=8)),
                           dict(created=job.updated + timedelta(seconds=1))):
                ScreenIncident.objects.filter(pk=frame.pk).update(**change)
                self.call("replay_test_frame", error=True, **args)
                frame.save()
            self.grant.scan_events = True
            self.grant.save()
            for change in (dict(action="events"), dict(active=True), dict(detail=dict(count=True)), dict(detail=dict(count=2))):
                Job.objects.filter(pk=job.pk).update(**change)
                self.call("replay_test_frame", error=True, **args)
                job.save()
            inspect.assert_not_called()

    def test_tier_inspection_requires_one_acknowledged_difficulty_tap_on_the_same_image(self):
        job, frame, args = self.tier_inspection()
        tap, = frame.decisions
        with patch("portal.tier_rule.inspect_tier_counts") as inspect:
            for records in ([], [dict(tap, target="row_context")], [tap, tap], [tap, dict(tap, frame=54, target="row_context")],
                            [tap, dict(tap, x=200, target="row_context")], [dict(tap, count=2)], [dict(tap, count=True)],
                            [dict(tap, seq=0)], [dict(tap, frame=0)], [dict(tap, x=540)], [dict(tap, y=1200)]):
                ScreenIncident.objects.filter(pk=frame.pk).update(decisions=records)
                self.call("replay_test_frame", error=True, **args)
            frame.save()
            job.screen_incidents.create(phase="selection", created=frame.created, decisions=[tap])
            self.call("replay_test_frame", error=True, **args)
            inspect.assert_not_called()

    def test_tier_inspection_refuses_invalid_or_unbounded_measurements(self):
        _, _, args = self.tier_inspection()
        row = dict(row=1, stp=10, clears=1, selected=True)
        with patch("portal.tier_rule.inspect_tier_counts") as inspect:
            for rows in ([dict(row, raw="PRIVATE")], [dict(row, row=True)], [dict(row, stp=10000)],
                         [dict(row, clears=-1)], [dict(row, selected=1)], [row, dict(row, row=2)],
                         [row, dict(row, row=2, selected=None)], [dict(row, row=i+1, selected=None) for i in range(11)]):
                inspect.return_value = rows
                self.call("replay_test_frame", error=True, **args)

    def test_granted_frame_replay_scopes_navigation_and_defeat_comparison(self):
        import cv2 as cv
        import numpy as np

        def create():
            return Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                      detail={"id": "grass"})
        job, other = create(), create()
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        jpeg = b"\xff\xd8\xffPRIVATE\xff\xd9"
        frame = ScreenIncident.objects.create(job=job, phase="event_run", screenshot=jpeg)
        unrelated = ScreenIncident.objects.create(job=other, phase="event_run", screenshot=jpeg)
        result = ScreenIncident.objects.create(job=job, phase="results", screenshot=jpeg)
        image = np.zeros((1200, 540, 3), np.uint8)
        image[480:640, 80:460] = 200
        valid = cv.imencode(".jpg", image)[1].tobytes()
        query = ScreenIncident.objects.create(job=job, phase="results", screenshot=valid)
        wrong_phase = ScreenIncident.objects.create(job=job, phase="login", screenshot=valid)
        with patch("portal.replay_frame.replay_frame", return_value={"match": True}) as replay:
            data = self.call("replay_test_frame", job_id=str(job.pk), incident_id=frame.pk)
            self.assertEqual(data, {"match": True})
            actual, quest, raw = replay.call_args.args
            self.assertEqual((actual, quest.key, raw), (job, "grass", jpeg))
            comparison = self.call("replay_test_frame", job_id=str(job.pk), incident_id=query.pk)
            self.assertEqual(comparison, {"defeat": dict(samples=0, whole_matches=0, partition_matches=0,
                                                        earlier_ids=[], whole_ids=[], partition_ids=[], evidence="insufficient")})
            for item, incident in ((other, unrelated), (job, unrelated), (other, query), (job, result), (job, wrong_phase)):
                self.call("replay_test_frame", error=True, job_id=str(item.pk), incident_id=incident.pk)
            job.detail = {"id": "retired"}
            job.save()
            self.call("replay_test_frame", error=True, job_id=str(job.pk), incident_id=frame.pk)
            job.detail = {"id": "grass"}
            job.save()
            for expired in (frame, query):
                ScreenIncident.objects.filter(pk=expired.pk).update(created=timezone.now()-timedelta(days=8))
                self.call("replay_test_frame", error=True, job_id=str(job.pk), incident_id=expired.pk)
            replay.assert_called_once()

    def test_unknown_outcome_visible_without_counting_a_win(self):
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="success",
                                 detail=dict(id="grass", outcome_unknown=True, count=2, done=2, victories=1,
                                             usage={"1": dict(calls=1, unpriced=0, micro_usd=3000),
                                                    "2": dict(calls=1, unpriced=0, micro_usd=7000)}))
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        log = self.call("get_job_log", job_id=str(job.pk))
        self.assertEqual((log["outcome_unknown"], log["done"], log["victories"]), (True, 2, 1))
        recent, = self.call("get_test_diagnostics")["recent"]
        self.assertIsNone(recent["usd_per_win"])
        group = self.call("get_test_diagnostics", evidence="grant")["evidence"]["ordinary"]
        self.assertEqual((group["jobs"], group["successful_jobs"], group["unknown_jobs"]), (1, 0, 1))
        self.assertEqual((group["victories"], group["missing_wins"], group["known_micro_usd"]), (1, 1, 10000))
        self.assertIsNone(group["usd_per_win"])

    def test_interrupted_checkpoint_preserves_known_amounts_without_complete_prices(self):
        from .pool import LOST

        first = dict(calls=1, unpriced=0, micro_usd=93, navigation_micro_usd=93, new_tiers=1)
        detail = dict(id="grass", phase="paused", message=LOST, count=2, done=1, victories=1,
                      usage={"1": first, "2": dict(calls=0, unpriced=0, micro_usd=0)})
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="error", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        log = self.call("get_job_log", job_id=str(job.pk))
        recent, = self.call("get_test_diagnostics")["recent"]
        group = self.call("get_test_diagnostics", evidence="grant")["evidence"]["ordinary"]
        self.assertIs(log["evidence_incomplete"], True)
        self.assertIs(recent["evidence_incomplete"], True)
        self.assertEqual((log["usage_total"]["micro_usd"], log["usage_total"]["unpriced"]), (93, 0))
        self.assertIsNone(log["usage_total"]["micro_usd_per_new_tier"])
        self.assertIsNone(recent["micro_usd"])
        self.assertIsNone(recent["usd_per_win"])
        self.assertFalse({"micro_usd", "navigation_micro_usd"}.intersection(recent["first_round"]))
        self.assertEqual((group["known_micro_usd"], group["unpriced"], group["victories"]), (93, 0, 1))
        self.assertEqual((group["unknown_jobs"], group["missing_wins"], group["incomplete_cost_jobs"]), (1, 1, 1))
        self.assertEqual((group["first"]["incomplete_cost_rows"], group["later"]["incomplete_cost_rows"]), (1, 1))
        self.assertIsNone(group["usd_per_win"])
        job.refresh_from_db()
        self.assertEqual(job.detail, detail)
        for active, result, phase, message in ((False, "error", "paused", "paused"), (True, "error", "paused", LOST),
                                               (False, "error", "battle", LOST), (False, "stopped", "paused", LOST)):
            job.active, job.result = active, result
            job.detail = dict(detail, phase=phase, message=message, usage={"1": detail["usage"]["2"]})
            job.save()
            self.assertNotIn("evidence_incomplete", self.call("get_job_log", job_id=str(job.pk)))
            recent, = self.call("get_test_diagnostics")["recent"]
            self.assertNotIn("evidence_incomplete", recent)
            self.assertEqual((recent["micro_usd"], recent["first_round"]["micro_usd"]), (0, 0))

    def test_departure_identity_is_an_inspected_worker_diagnostic_independent_of_outcome(self):
        self.t.provider = "vmos"
        self.t.save()
        pair = dict(departure_identity="matched", departure_seq=1)
        detail = dict(id="scan-"+"a"*24, count=1, done=1, sent=2, verified=1, victories=0, outcome_unknown=True,
                      worker_version="a"*64, workerControl="vmos_session_v1", phase="off", routes={}, **pair)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.all_stages = True
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.assertTrue(pair.keys().isdisjoint(self.call("get_job_log", job_id=str(job.pk))))
        for metadata in (False, True):
            result = self.call("get_job_log", **args, metadata_only=metadata)
            self.assertEqual({k: result[k] for k in pair}, pair)
            self.assertTrue(result["outcome_unknown"])
            self.assertNotIn("outcome_source", result)
        for change in (dict(departure_seq=True), dict(departure_identity="private"), dict(routes=dict(agentInputs=1)),
                       dict(worker_version="mixed"), dict(workerControl=None), dict(count=2)):
            job.detail = detail | change
            job.save()
            self.assertTrue(pair.keys().isdisjoint(self.call("get_job_log", **args)))
        job.detail = detail
        job.stop = "stop"
        job.save()
        self.assertTrue(pair.keys().isdisjoint(self.call("get_job_log", **args)))

    def test_reward_pair_requires_verified_plays_but_not_departure_evidence_or_an_outcome(self):
        self.t.provider = "vmos"
        self.t.save()
        pair = dict(reward_pair="increased", reward_seq=12)
        departure = dict(departure_identity="matched", departure_seq=2)
        detail = dict(id="scan-"+"a"*24, count=1, done=1, sent=1, verified=1, victories=0, outcome_unknown=True,
                      worker_version="a"*64, workerControl="vmos_session_v1", phase="off", routes={},
                      plays=[dict(round=1, seq=1, outcome="seen_on_field")], **pair)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="success",
                                 options={"testRun": True}, detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.all_stages = True
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.assertTrue(pair.keys().isdisjoint(self.call("get_job_log", job_id=str(job.pk))))
        for metadata in (False, True):
            result = self.call("get_job_log", **args, metadata_only=metadata)
            self.assertEqual({k: result[k] for k in pair}, pair)
            self.assertTrue(departure.keys().isdisjoint(result))
            self.assertTrue(result["outcome_unknown"])
            self.assertEqual(result["victories"], 0)
            self.assertNotIn("outcome_source", result)
        shadow = dict(reward_caption="defeat_pair", reward_samples=5)
        job.detail = detail | shadow
        job.save()
        for metadata in (False, True):
            result = self.call("get_job_log", **args, metadata_only=metadata)
            self.assertEqual({k: result[k] for k in shadow}, shadow)
            self.assertTrue(result["outcome_unknown"])
            self.assertEqual(result["victories"], 0)
            self.assertNotIn("outcome_source", result)
        self.assertTrue(shadow.keys().isdisjoint(self.call("get_job_log", job_id=str(job.pk))))
        for change in (dict(reward_caption="private"), dict(reward_samples=True), dict(reward_samples=1),
                       dict(reward_pair="no_panel"), dict(reward_pair="single_panel"), dict(outcome_unknown=False),
                       dict(victories=1), dict(outcome_source="paired_caption")):
            job.detail = detail | shadow | change
            job.save()
            result = self.call("get_job_log", **args)
            self.assertTrue(shadow.keys().isdisjoint(result))
            self.assertEqual(result["reward_seq"], 12)
        job.detail = detail | dict(sampled_pair="clear", reward_pair="no_panel")
        job.save()
        self.assertNotIn("sampled_pair", self.call("get_job_log", job_id=str(job.pk)))
        for metadata in (False, True):
            result = self.call("get_job_log", **args, metadata_only=metadata)
            self.assertEqual((result["sampled_pair"], result["reward_seq"]), ("clear", 12))
            self.assertTrue(result["outcome_unknown"])
            self.assertNotIn("outcome_source", result)
        for change in (dict(sampled_pair=[]), dict(sampled_pair="private"), dict(outcome_unknown=False),
                       dict(usage={"1": dict(neutral_next_seq=13, neutral_next_returned=0)}),
                       dict(outcome_source="paired_hud"), dict(victories=1)):
            job.detail = detail | dict(sampled_pair="none") | change
            job.save()
            self.assertNotIn("sampled_pair", self.call("get_job_log", **args))
        job.detail = detail | shadow | dict(reward_seq=True, sampled_pair="clear")
        job.save()
        self.assertTrue((pair.keys() | shadow.keys() | {"sampled_pair"}).isdisjoint(self.call("get_job_log", **args)))
        for change in (dict(reward_seq=True), dict(reward_pair="private"), dict(plays_truncated=True), dict(plays=[]),
                       dict(verified=0), dict(usage={"1": dict(neutral_return_reconnect=1)}),
                       dict(usage={"1": dict(neutral_next_seq=14)})):
            job.detail = detail | departure | change
            job.save()
            result = self.call("get_job_log", **args)
            self.assertTrue(pair.keys().isdisjoint(result))
            self.assertEqual({k: result[k] for k in departure}, departure)
        for change in (dict(routes=dict(agentInputs=1)), dict(worker_version="mixed"), dict(workerControl=None),
                       dict(count=2), dict(operatorReceipt={}), dict(phase="paused")):
            job.detail = detail | change
            job.save()
            self.assertTrue(pair.keys().isdisjoint(self.call("get_job_log", **args, metadata_only=True)))
        job.detail = detail
        job.stop = "stop"
        job.save()
        self.assertTrue(pair.keys().isdisjoint(self.call("get_job_log", **args)))

    def test_late_caption_is_only_a_paired_diagnostic_on_verified_unknown_worker_runs(self):
        self.t.provider = "vmos"
        self.t.save()
        flags = dict(late_caption_source=2, late_caption_state=0)
        row = dict(neutral_caption_no_play=1, clear_gaps=1)
        detail = dict(id="grass", count=1, done=1, sent=1, verified=1, victories=0, outcome_unknown=True,
                      worker_version="a"*64, workerControl="vmos_session_v1", phase="off", routes={},
                      plays=[dict(round=1, seq=1, outcome="seen_on_field")], usage={"1": row}, **flags)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.assertTrue(flags.keys().isdisjoint(self.call("get_job_log", job_id=str(job.pk))))
        for metadata in (False, True):
            result = self.call("get_job_log", **args, metadata_only=metadata)
            self.assertEqual({k: result[k] for k in flags}, flags)
            self.assertTrue(result["outcome_unknown"])
            self.assertNotIn("outcome_source", result)
        for change in (dict(late_caption_source=True), dict(late_caption_state=5), dict(late_caption_state=None),
                       dict(worker_version="mixed"), dict(plays=[]), dict(routes=dict(agentInputs=1)),
                       dict(outcome_source="paired_hud"), dict(usage={"1": dict(row, neutral_return_reconnect=1)}),
                       dict(usage={"1": dict(row, neutral_caption_clear=1)}), dict(usage={"1": dict(row, clear_gaps=0)})):
            job.detail = detail | change
            job.save()
            self.assertTrue(flags.keys().isdisjoint(self.call("get_job_log", **args, metadata_only=True)))

    def test_neutral_next_receipt_requires_one_closed_inspected_run_with_a_single_ack(self):
        step = dict(neutral_from_x=270, neutral_from_y=1129, neutral_to_x=396, neutral_to_y=1129,
                    neutral_next_seq=8, neutral_next_sent=1, neutral_next_returned=0,
                    neutral_request_ms=600, neutral_frame_ms=850)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run",
                                 detail={"id": "grass", "count": 1, "usage": {"1": step}})
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk))
        key = "neutral_next_receipt"
        active = self.call("get_job_log", inspect_frames=True, **args)
        self.assertNotIn(key, active)
        self.assertNotIn("neutral_request_ms", active)
        job.active = False
        job.save()
        self.assertNotIn(key, self.call("get_job_log", **args))
        closed = self.call("get_job_log", inspect_frames=True, **args)
        self.assertEqual((closed["neutral_request_ms"], closed["neutral_frame_ms"]), (600, 850))
        self.assertEqual(closed[key],
                         dict(from_x=270, from_y=1129, to_x=396, to_y=1129, ack_seq=8, returned=False))
        step["neutral_next_returned"] = 1
        job.save()
        self.assertIs(self.call("get_job_log", inspect_frames=True, **args)[key]["returned"], True)
        for field, value in (("neutral_to_x", 540), ("neutral_next_sent", 2), ("neutral_next_seq", True)):
            original, step[field] = step[field], value
            job.save()
            self.assertNotIn(key, self.call("get_job_log", inspect_frames=True, **args))
            step[field] = original
        job.detail["count"] = 2
        job.save()
        multi = self.call("get_job_log", inspect_frames=True, **args)
        self.assertNotIn(key, multi)
        self.assertNotIn("neutral_request_ms", multi)

    def test_clear_shadow_only_for_an_inspected_closed_single_unknown_result(self):
        key = "neutral_clear_shadow"
        strict = "neutral_clear_qualified"
        row = dict(neutral_caption_clear=1, neutral_clear_shadow=1, neutral_play_gap=0,
                   neutral_safety_safe=1, neutral_clear_qualified=1)
        detail = dict(id="grass", count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True, usage={"1": row})
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk))
        self.assertNotIn(key, self.call("get_job_log", inspect_frames=True, **args))
        job.active = False
        job.result = "success"
        job.save()
        basic = self.call("get_job_log", **args)
        self.assertFalse({key, strict, "neutral_safety"} & basic.keys())
        data = self.call("get_job_log", inspect_frames=True, **args)
        self.assertIs(data[key], True)
        self.assertIs(data[strict], True)
        self.assertEqual(data["neutral_safety"], "safe")
        self.assertIs(data["outcome_unknown"], True)
        self.assertEqual(data["victories"], 0)
        for change in (dict(sent=0, verified=0), dict(verified=1), dict(sent=True, verified=1),
                       dict(usage={"1": dict(row, neutral_play_gap=1)}),
                       dict(usage={"1": dict(row, neutral_clear_qualified=True)}),
                       dict(usage={"1": dict(row, neutral_safety_hud_unreadable=1)})):
            job.detail = dict(detail, **change)
            job.save()
            data = self.call("get_job_log", inspect_frames=True, **args)
            self.assertIs(data[key], True)
            self.assertNotIn(strict, data)
            if "neutral_safety_hud_unreadable" in job.detail["usage"]["1"]:
                self.assertNotIn("neutral_safety", data)
        for change in (dict(count=2), dict(done=0), dict(victories=1), dict(victories=False), dict(outcome_unknown=False),
                       dict(usage={"1": dict(row, neutral_caption_defeat=1)}),
                       dict(usage={"1": dict(row, neutral_clear_shadow=True)})):
            job.detail = dict(detail, **change)
            job.save()
            data = self.call("get_job_log", inspect_frames=True, **args)
            self.assertFalse({key, strict} & data.keys())

    def test_video_stats_only_expose_the_complete_summary_on_closed_opt_in_tests(self):
        self.t.provider = "vmos"
        self.t.save()
        stats = dict(code=0, fresh=920, late=3, span_ms=180100, pts_span_ms=180060, gap_ms=400, lag_ms=65, first_ms=80)
        detail = dict(id="grass", count=1, videoProbe=True, videoStats=stats)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.assertNotIn("video_stats", self.call("get_job_log", **args))
        job.active = False
        job.save()
        self.assertNotIn("video_stats", self.call("get_job_log", job_id=str(job.pk)))
        self.assertNotIn("video_stats", self.call("get_job_log", **args, metadata_only=True))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        plain = self.rpc("/mcp", read, "get_job_log", **args).json()["result"]
        self.assertNotIn("video_stats", plain["content"][0]["text"])
        job.detail = dict(id="grass", count=1)
        job.save()
        legacy = self.call("get_job_log", **args)
        self.assertEqual(legacy["job_id"], str(job.pk))
        self.assertNotIn("video_stats", legacy)
        for outcome, code in (("success", 0), ("stopped", 1), ("incomplete", 2), ("error", 8), ("error", 9)):
            expected = dict(stats, code=code)
            job.result, job.detail = outcome, dict(detail, videoStats=expected)
            job.save()
            result = self.call("get_job_log", **args)
            self.assertEqual((result["video_stats"], result["result"]), (expected, outcome))
            self.assertTrue({"videoStats", "videoProbe"}.isdisjoint(result))
        for change in (dict(videoProbe=False), dict(videoProbe=1), dict(count=True), dict(count=2), dict(retryOf=str(uuid4())),
                       dict(videoStats={}), dict(videoStats=dict(stats, code=10)), dict(videoStats=dict(stats, fresh=True)),
                       dict(videoStats=dict(stats, gap_ms=-1)), dict(videoStats=dict(stats, span_ms=180000)),
                       dict(videoStats=dict(stats, extra="PRIVATE"))):
            job.detail = dict(detail, **change)
            job.save()
            result = self.call("get_job_log", **args)
            self.assertNotIn("video_stats", result)
            self.assertNotIn("PRIVATE", str(result))

    def test_paired_source_only_for_committed_closed_single_run(self):
        self.t.provider = "vmos"
        self.t.save()
        detail = dict(count=1, done=1, sent=2, verified=2, victories=0, outcome_source="paired_caption")
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.assertNotIn("outcome_source", self.call("get_job_log", **args))
        job.active = False
        for source, wins in (("paired_caption", 0), ("paired_caption", 1), ("paired_hud", 0), ("paired_hud", 1)):
            job.detail = dict(detail, victories=wins, outcome_source=source)
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual((data["outcome_source"], data["victories"]), (source, wins))
            self.assertNotIn("neutral_pair", data)
        job.detail = dict(detail, retryOf=str(uuid4()))
        job.save()
        self.assertEqual(self.call("get_job_log", **args)["outcome_source"], "paired_caption")
        self.assertNotIn("outcome_source", self.call("get_job_log", job_id=str(job.pk)))
        self.assertNotIn("outcome_source", self.call("get_job_log", **args, metadata_only=True))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        self.assertNotIn("outcome_source", self.rpc("/mcp", read, "get_job_log", **args).text)
        job.result = "incomplete"
        job.save()
        self.assertNotIn("outcome_source", self.call("get_job_log", **args))
        job.result = "success"
        for change in (dict(verified=1), dict(count=2), dict(victories=True), dict(outcome_unknown=True),
                       dict(operatorReceipt={}), dict(routes={"agentInputs": 1}), dict(usage={"1": {"neutral_caption_clear": 1}}),
                       dict(victories=1, usage={"1": {"neutral_caption_defeat": 1}}), dict(usage={"1": {"gap_block_hard": 1}}),
                       dict(usage={"1": {"neutral_block_hard": 1}}), dict(usage={"1": {"neutral_resource_token": 1}}),
                       dict(outcome_source="PRIVATE"), dict(usage={"1": {"gap_pair_clear": 1}}),
                       dict(usage={"1": {"neutral_clear_shadow": 1}})):
            job.detail = detail | change
            job.save()
            self.assertNotIn("outcome_source", self.call("get_job_log", **args))
        job.detail = dict(count=1, done=1, sent=2, verified=2, victories=1, usage={"1": {"neutral_pair_clear": 1}})
        job.save()
        self.assertTrue({"outcome_source", "neutral_pair"}.isdisjoint(self.call("get_job_log", **args)))

    def test_caption_hand_counts_only_on_inspected_closed_single_runs(self):
        hand = dict(caption_hand_changed=1024, caption_hand_locked=1, caption_hand_late=2,
                    caption_hand_ready=1020, caption_hand_blocked=1)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="incomplete",
                                 detail=dict(count=1, usage={"1": hand}))
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        log = self.call("get_job_log", **args)
        self.assertEqual(log["usage"]["1"], hand)
        self.assertTrue(hand.keys().isdisjoint(log["usage_total"]))
        self.assertEqual(self.call("get_job_log", job_id=str(job.pk))["usage"]["1"], {})
        for invalid in (dict(caption_hand_locked=1), dict(hand, caption_hand_changed=1025),
                        dict(hand, caption_hand_private=1), dict(hand, caption_hand_ready=True),
                        dict(hand, caption_hand_ready=0), dict(hand, caption_hand_ready=1021)):
            job.detail["usage"]["1"] = dict(invalid, caption_close_pending=1)
            job.save()
            self.assertEqual(self.call("get_job_log", **args)["usage"]["1"], dict(caption_close_pending=1))
        job.detail.update(count=2, usage={"1": hand})
        job.save()
        self.assertEqual(self.call("get_job_log", **args)["usage"]["1"], {})

    def test_tier_checks_only_expose_one_complete_pair_on_verified_unknown_runs(self):
        self.t.provider = "vmos"
        self.t.save()
        pair = dict(tier_return_matched=1, tier_counter_readable=1)
        detail = dict(count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True, usage={"1": pair})
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.assertNotIn("tier_return_", str(self.call("get_job_log", **args)))
        job.active = False
        job.save()
        self.assertNotIn("tier_counter_", str(self.call("get_job_log", job_id=str(job.pk))))
        for metrics in (pair, dict(tier_return_matched_switch=1, tier_counter_readable=1),
                        dict(tier_return_ambiguous=1, tier_counter_no_glyph=1)):
            job.detail = dict(detail, usage={"1": metrics})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual(data["usage"]["1"], metrics)
            self.assertTrue(metrics.keys().isdisjoint(data["usage_total"]))
            self.assertEqual((data["outcome_unknown"], data["victories"]), (True, 0))
        job.detail = dict(detail, usage={"1": dict(pair, neutral_return_reconnect=1)})
        job.save()
        data = self.call("get_job_log", **args)
        self.assertEqual(data["usage"]["1"], pair)
        self.assertIs(data["neutral_return_reconnect"], True)
        invalid = (dict(tier_return_matched=1), dict(pair, tier_return_matched=True), dict(pair, tier_counter_readable=1.0),
                   dict(pair, tier_counter_conflict=1), dict(pair, tier_return_PRIVATE=1),
                   dict(pair, tier_return_matched_switch=1))
        for change in (dict(verified=1), dict(outcome_unknown=False), dict(count=2), dict(routes={"agentInputs": 1}),
                       *(dict(usage={"1": row}) for row in invalid)):
            job.detail = detail | change
            job.save()
            self.assertEqual(self.call("get_job_log", **args)["usage"]["1"], {})

    def test_independent_clear_is_only_a_verified_unknown_round_diagnostic(self):
        self.t.provider = "vmos"
        self.t.save()
        key = "neutral_independent_clear"
        row = dict(neutral_caption_clear=1, neutral_pair_blocked=1, neutral_block_resource_mixed=1,
                   neutral_resource_token=1, neutral_independent_clear=1)
        plays = [dict(round=1, seq=i, outcome="seen_on_field") for i in (1, 2)]
        detail = dict(count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True, usage={"1": row}, plays=plays)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", active=False, detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.assertNotIn(key, str(self.call("get_job_log", job_id=str(job.pk))))
        data = self.call("get_job_log", **args)
        self.assertEqual(data["usage"]["1"], {key: 1})
        self.assertNotIn(key, data["usage_total"])
        self.assertEqual((data["victories"], data["outcome_unknown"]), (0, True))
        for change in (dict(verified=1), dict(routes={"agentInputs": 1}), dict(outcome_source="paired_hud"),
                       dict(plays_truncated=True), dict(plays=plays[::-1]), dict(plays=plays[:1]),
                       dict(plays=[plays[0], dict(plays[1], outcome="unverified")]),
                       *(dict(usage={"1": row | extra}) for extra in (
                           {key: True}, dict(neutral_caption_defeat=1), dict(gap_pair_clear=1),
                           dict(neutral_return_reconnect=1), dict(neutral_resource_anchor=1)))):
            job.detail = detail | change
            job.save()
            self.assertNotIn(key, str(self.call("get_job_log", **args)))

    def test_pre_gap_snapshot_uses_the_original_segment_without_requiring_review(self):
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", active=False)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        detail = dict(id="grass", count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True)
        args = dict(job_id=str(job.pk), inspect_frames=True)
        for pair, ticket in ((0, 0), (3, 1), (4, 0)):
            flags = dict(pre_gap_pair=pair, pre_gap_ticket=ticket)
            row = dict(flags, clear_gaps=1, neutral_caption_no_candidate=1)
            job.detail = dict(detail, usage={"1": row})
            job.save()
            log = self.call("get_job_log", **args)
            self.assertEqual(log["usage"]["1"], dict(flags, clear_gaps=1))
            self.assertTrue(flags.keys().isdisjoint(log["usage_total"]))
            self.assertIs(log["outcome_unknown"], True)
        self.assertNotIn("pre_gap_", str(self.call("get_job_log", job_id=str(job.pk))))
        for change in (dict(pre_gap_pair=True), dict(pre_gap_ticket=-1), dict(pre_gap_ticket=2), dict(pre_gap_pair=5),
                       dict(pre_gap_extra=1), dict(clear_gaps=2), dict(neutral_return_reconnect=1)):
            job.detail = dict(detail, usage={"1": row | change})
            job.save()
            self.assertNotIn("pre_gap_", str(self.call("get_job_log", **args)))

    def test_gap_observation_has_a_complete_ordered_chain(self):
        flags = dict(gap_had_candidate=1, gap_same_pair=1, gap_fresh_peer=0)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", active=False)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        for change in ({}, dict(gap_same_pair=True), dict(gap_fresh_peer=2), dict(gap_had_candidate=0),
                       dict(neutral_return_reconnect=1), dict(neutral_caption_defeat=1)):
            row = flags | dict(neutral_caption_gap_before_review=1) | change
            job.detail = dict(id="grass", count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True,
                              usage={"1": row})
            job.save()
            result = self.call("get_job_log", job_id=str(job.pk), inspect_frames=True)
            observed = result["usage"]["1"]
            self.assertEqual({k: observed[k] for k in flags if k in observed}, {} if change else flags)
            self.assertTrue(result["outcome_unknown"])

    def test_gap_pair_only_describes_one_pre_review_reconnect_on_a_verified_unknown_run(self):
        row = dict(clear_gaps=1, neutral_play_gap=1, neutral_caption_unknown=1)
        detail = dict(id="grass", count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success",
                                 detail=dict(detail, usage={"1": dict(row, gap_pair_clear=1)}))
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        flags = {"gap_pair", "gap_block", "neutral_pair", "neutral_block"}
        self.assertTrue(flags.isdisjoint(self.call("get_job_log", **args)))
        job.active = False
        job.save()
        self.assertTrue(flags.isdisjoint(self.call("get_job_log", job_id=str(job.pk))))
        for label, block in (("clear", None), ("defeat", None), ("blocked", None), ("blocked", "resource_mixed")):
            metrics = row | {"gap_pair_" + label: 1, "neutral_resource_aligned": 1}
            if block:
                metrics["gap_block_" + block] = 1
            job.detail = dict(detail, usage={"1": metrics})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual((data["gap_pair"], data.get("gap_block")), (label, block))
            self.assertNotIn("neutral_resource", data)
            self.assertEqual((data["outcome_unknown"], data["victories"], data["neutral_play_gap"]), (True, 0, True))
            self.assertTrue({"neutral_pair", "neutral_block"}.isdisjoint(data))
        metrics = dict(row, gap_pair_blocked=1, gap_block_resource_mixed=1)
        for change in (dict(clear_gaps=2), dict(clear_gaps=True), dict(neutral_play_gap=0), dict(neutral_return_reconnect=1),
                       dict(neutral_clear_shadow=1), dict(neutral_caption_clear=1, neutral_caption_defeat=1),
                       dict(gap_pair_clear=1), dict(gap_pair_blocked=True), dict(gap_pair_PRIVATE=1), dict(gap_block_PRIVATE=1),
                       dict(gap_block_resource_mixed=1.0), dict(gap_block_hard=1), dict(neutral_pair_defeat=1),
                       dict(neutral_block_other=1)):
            with self.subTest(change=change):
                job.detail = dict(detail, usage={"1": metrics | change})
                job.save()
                data = self.call("get_job_log", **args)
                self.assertTrue(flags.isdisjoint(data))
                self.assertNotIn("PRIVATE", str(data))

    def test_neutral_pair_only_exposes_one_class_on_a_verified_unknown_test_run(self):
        row = dict(neutral_pair_clear=1)
        detail = dict(id="grass", count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True, usage={"1": row})
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.assertNotIn("neutral_pair", self.call("get_job_log", **args))
        job.active = False
        job.save()
        self.assertNotIn("neutral_pair", self.call("get_job_log", job_id=str(job.pk)))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        plain = self.rpc("/mcp", read, "get_job_log", **args).json()["result"]
        self.assertNotIn("neutral_pair", plain["content"][0]["text"])
        for label in ("clear", "defeat", "unknown", "conflict", "blocked", "hud", "words", "direction", "unpaired"):
            metrics = {"neutral_pair_" + label: 1}
            job.detail = dict(detail, usage={"0": {}, "1": metrics})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual(data["neutral_pair"], label)
            self.assertEqual((data["outcome_unknown"], data["victories"]), (True, 0))
            self.assertNotIn("neutral_pair_", str(data))
            self.assertNotIn("neutral_block", data)
        blocked = dict(neutral_pair_blocked=1)
        for reason in ("conflict", "hard", "masked", "other", "missing", "numbers", "joined", "symbol", "mixed",
                       "resource_numbers", "resource_symbol", "resource_mixed"):
            job.detail = dict(detail, usage={"1": blocked | {"neutral_block_" + reason: 1}})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual((data["neutral_pair"], data["neutral_block"]), ("blocked", reason))
            self.assertEqual((data["outcome_unknown"], data["victories"]), (True, 0))
            self.assertNotIn("neutral_block_", str(data))
            self.assertNotIn("neutral_resource", data)
        resource = dict(blocked, neutral_block_resource_mixed=1)
        for tag in ("token", "position", "anchor", "aligned"):
            job.detail = dict(detail, usage={"1": resource | {"neutral_resource_" + tag: 1}})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual((data["neutral_block"], data["neutral_resource"]), ("resource_mixed", tag))
        for metrics in (dict(resource, neutral_resource_PRIVATE=1), dict(resource, neutral_resource_token=True),
                        dict(resource, neutral_resource_token=1, neutral_resource_aligned=1),
                        dict(blocked, neutral_block_hard=1, neutral_resource_token=1)):
            job.detail = dict(detail, usage={"1": metrics})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual(data["neutral_pair"], "blocked")
            self.assertNotIn("neutral_resource", str(data))
        for metrics in (dict(row, neutral_block_hard=1), dict(row, neutral_block_resource_mixed=1),
                        dict(blocked, neutral_block_missing=1, neutral_block_hard=1), dict(blocked, neutral_block_hard=True),
                        dict(blocked, neutral_block_hard=1.0), dict(blocked, neutral_block_PRIVATE=1),
                        dict(blocked, neutral_block_hard=1, neutral_block_PRIVATE=0),
                        dict(blocked, neutral_block_hard=1, neutral_block_masked=1)):
            job.detail = dict(detail, usage={"1": metrics})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual(data["neutral_pair"], "clear" if metrics.get("neutral_pair_clear") else "blocked")
            self.assertNotIn("neutral_block", str(data))
        for change in (dict(count=2), dict(done=0), dict(sent=0, verified=0), dict(verified=1),
                       dict(sent=True, verified=1), dict(victories=1), dict(outcome_unknown=False),
                       dict(operatorReceipt={}), dict(routes={"agentInputs": 1}), dict(usage={"1": row, "2": {}})):
            job.detail = dict(detail, **change)
            job.save()
            self.assertNotIn("neutral_pair", self.call("get_job_log", **args))
        for metrics in (dict(row, neutral_pair_clear=True), dict(row, neutral_pair_clear=1.0),
                        dict(row, neutral_pair_clear=2), dict(row, neutral_pair_defeat=1),
                        dict(row, neutral_pair_PRIVATE=0), dict(neutral_pair_PRIVATE=1),
                        dict(row, neutral_return_reconnect=1)):
            job.detail = dict(detail, usage={"1": metrics})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertNotIn("neutral_pair", str(data))
            self.assertNotIn("PRIVATE", str(data))
        job.result, job.detail = "incomplete", detail
        job.save()
        self.assertNotIn("neutral_pair", self.call("get_job_log", **args))

    def test_local_clear_shadow_and_return_reconnect_are_scoped_independent_diagnostics(self):
        row = dict(neutral_caption_clear=1, neutral_safety_sensitive=1, neutral_reject_gap=1,
                   neutral_clear_local=1, neutral_local_shadow=1, neutral_return_reconnect=1)
        detail = dict(id="grass", count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True, usage={"1": row})
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        flags = {"neutral_return_reconnect", "neutral_local_shadow", "neutral_local_rejection"}
        self.assertTrue(flags.isdisjoint(self.call("get_job_log", **args)))
        job.active = False
        job.save()
        self.assertTrue(flags.isdisjoint(self.call("get_job_log", job_id=str(job.pk))))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        plain = self.rpc("/mcp", read, "get_job_log", **args).json()["result"]
        self.assertTrue(flags.isdisjoint(json.loads(plain["content"][0]["text"])))
        data = self.call("get_job_log", **args)
        self.assertIs(data["neutral_return_reconnect"], True)
        self.assertIs(data["neutral_local_shadow"], True)
        self.assertEqual(data["neutral_rejection"], "gap")
        self.assertTrue(data["outcome_unknown"])
        self.assertEqual(data["victories"], 0)
        self.assertNotIn("neutral_clear_local", str(data))
        self.assertNotIn("neutral_clear_shadow", data)
        for change in (dict(sent=0, verified=0), dict(verified=1), dict(verified=True), dict(done=0),
                       dict(victories=1), dict(outcome_unknown=False), dict(usage={"1": dict(row, neutral_caption_defeat=1)}),
                       dict(usage={"1": dict(row, neutral_local_shadow=True)}),
                       dict(usage={"1": dict(neutral_clear_local=1, neutral_return_reconnect=1, neutral_caption_clear=1)}),
                       dict(usage={"1": dict(neutral_return_reconnect=1)})):
            job.detail = dict(detail, **change)
            job.save()
            data = self.call("get_job_log", **args)
            self.assertNotIn("neutral_local_shadow", data)
            self.assertIs(data["neutral_return_reconnect"], True)
        job.detail = dict(detail, count=2)
        job.save()
        self.assertTrue(flags.isdisjoint(self.call("get_job_log", **args)))

    def test_local_rejection_requires_one_allowed_reason_and_preserves_legacy_shadow(self):
        row = dict(neutral_caption_clear=1, neutral_clear_shadow=1, neutral_local_reject_hud=1,
                   neutral_return_reconnect=True)
        detail = dict(id="grass", count=1, done=1, sent=1, verified=1, victories=0, outcome_unknown=True)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", active=False,
                                 detail=dict(detail, usage={"1": row}))
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        data = self.call("get_job_log", **args)
        self.assertEqual(data["neutral_local_rejection"], "hud")
        self.assertIs(data["neutral_clear_shadow"], True)
        self.assertNotIn("neutral_return_reconnect", data)
        for other in (dict(row, neutral_local_reject_hud=True), dict(row, neutral_local_reject_private=1),
                      dict(row, neutral_local_shadow=1), dict(neutral_caption_defeat=1, neutral_local_reject_hud=1),
                      dict(neutral_caption_clear=1, neutral_local_reject_PRIVATE=1)):
            job.detail = dict(detail, usage={"1": other})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertNotIn("neutral_local_rejection", data)
            self.assertNotIn("neutral_local_shadow", data)
            self.assertNotIn("PRIVATE", str(data))

    def test_private_caption_diagnostics_only_expose_the_kind_and_optional_hud(self):
        row = dict(neutral_caption_clear=1, neutral_local_reject_private=1, neutral_reject_sensitive=1,
                   neutral_private_digits=1, neutral_private_hud=0, neutral_private_text="PRIVATE")
        detail = dict(id="grass", count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True, usage={"1": row})
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        kind, hud = "neutral_private_kind", "neutral_private_hud"
        self.assertTrue({kind, hud}.isdisjoint(self.call("get_job_log", **args)))
        job.active = False
        job.save()
        self.assertTrue({kind, hud}.isdisjoint(self.call("get_job_log", job_id=str(job.pk))))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        plain = self.rpc("/mcp", read, "get_job_log", **args).json()["result"]
        self.assertTrue({kind, hud}.isdisjoint(json.loads(plain["content"][0]["text"])))
        data = self.call("get_job_log", **args)
        self.assertEqual(data[kind], "digits")
        self.assertIs(data[hud], False)
        self.assertEqual((data["neutral_local_rejection"], data["neutral_rejection"]), ("private", "sensitive"))
        self.assertEqual((data["outcome_unknown"], data["victories"]), (True, 0))
        self.assertNotIn("PRIVATE", str(data))
        self.assertNotIn("neutral_private_digits", str(data))
        for label, flag in (("symbol", 1), ("other", None), ("digits", True), ("other", 2)):
            metrics = {"neutral_caption_defeat": 1, "neutral_private_" + label: 1}
            if flag is not None:
                metrics[hud] = flag
            job.detail = dict(detail, usage={"1": metrics})
            job.save()
            data = self.call("get_job_log", **args)
            self.assertEqual(data[kind], label)
            if type(flag) is int and flag == 1:
                self.assertIs(data[hud], True)
            else:
                self.assertNotIn(hud, data)

    def test_private_caption_diagnostics_require_one_unopposed_verified_result(self):
        row = dict(neutral_caption_clear=1, neutral_private_digits=1, neutral_private_hud=1)
        detail = dict(id="grass", count=1, done=1, sent=2, verified=2, victories=0, outcome_unknown=True, usage={"1": row})
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="incomplete", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True)
        keys = {"neutral_private_kind", "neutral_private_hud"}
        self.assertTrue(keys.isdisjoint(self.call("get_job_log", **args)))
        job.result = "success"
        bad = (dict(row, neutral_private_digits=True), dict(row, neutral_private_digits=2),
               dict(row, neutral_private_symbol=1), dict(row, neutral_private_other=False),
               dict(row, neutral_clear_shadow=1), dict(row, neutral_local_shadow=1),
               dict(row, neutral_caption_defeat=1), dict(neutral_caption_clear=1, neutral_private_hud=1),
               dict(neutral_caption_unknown=1, neutral_private_digits=1, neutral_private_hud=1))
        for change in (dict(count=2), dict(done=0), dict(sent=0, verified=0), dict(verified=1),
                       dict(victories=1), dict(outcome_unknown=False), *(dict(usage={"1": data}) for data in bad)):
            with self.subTest(change=change):
                job.detail = dict(detail, **change)
                job.save()
                self.assertTrue(keys.isdisjoint(self.call("get_job_log", **args)))

    def test_one_neutral_rejection_is_scoped_to_an_inspected_unknown_single(self):
        key = "neutral_rejection"
        row = dict(neutral_caption_defeat=1, neutral_reject_blocked=1, neutral_safety_blocked=1)
        detail = dict(id="grass", count=1, done=1, victories=0, outcome_unknown=True, usage={"1": row})
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", detail=detail)
        args = dict(job_id=str(job.pk), inspect_frames=True)
        self.call("get_job_log", error=True, **args)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        self.assertNotIn(key, self.call("get_job_log", **args))
        job.active, job.result = False, "success"
        job.save()
        blocked = self.call("get_job_log", **args)
        self.assertEqual(blocked[key], "blocked")
        self.assertEqual(blocked["neutral_safety"], "blocked")
        self.assertNotIn(key, self.call("get_job_log", job_id=str(job.pk)))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        data = self.rpc("/mcp", read, "get_job_log", **args).json()["result"]
        self.assertFalse(data.get("isError"))
        self.assertNotIn(key, json.loads(data["content"][0]["text"]))
        for name in ("fields", "sensitive", "symbol_only", "unreadable", "error"):
            job.detail = dict(detail, usage={"1": {"neutral_caption_clear": 1, "neutral_reject_" + name: 1}})
            job.save()
            self.assertEqual(self.call("get_job_log", **args)[key], name)
        for change in (dict(count=2), dict(outcome_unknown=False), dict(usage={"1": dict(row, neutral_reject_gap=1)}),
                       dict(usage={"1": dict(row, neutral_reject_blocked=True)}),
                       dict(usage={"1": dict(neutral_caption_clear=1, neutral_reject_private=1)}),
                       dict(usage={"1": dict(neutral_caption_clear=1, neutral_clear_shadow=1, neutral_reject_runner=1)})):
            job.detail = dict(detail, **change)
            job.save()
            self.assertNotIn(key, self.call("get_job_log", **args))

    def test_caption_is_isolated_from_normal_history_and_replay(self):
        usage = {"1": {"neutral_caption_clear": 1, "neutral_caption_private": 1, "neutral_review_gap": 0}}
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", detail={"id": "grass", "usage": usage})
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        row = job.screen_incidents.create(phase="caption", screenshot=b"\xff\xd8\xffTEST\xff\xd9", decisions=[{"gap": True}])
        args = dict(job_id=str(job.pk))
        ref = dict(args, incident_id=row.pk)
        active = self.call("get_job_log", inspect_frames=True, **args)
        self.assertNotIn("caption_id", active)
        self.assertNotIn("neutral_caption", active)
        self.assertNotIn("neutral_review_gap", active)
        self.call("get_job_screenshot", error=True, **ref)
        job.active = False
        job.save()
        normal = self.call("get_job_log", **args)
        self.assertNotIn("caption_id", normal)
        self.assertNotIn("neutral_caption", normal)
        self.assertNotIn("neutral_review_gap", normal)
        data = self.call("get_job_log", inspect_frames=True, **args)
        self.assertEqual(data["neutral_caption"], "clear")
        self.assertIs(data["neutral_review_gap"], False)
        self.assertNotIn("neutral_play_gap", data)
        usage["1"].update(neutral_review_gap=1, neutral_play_gap=0, neutral_caption_sensitive=1)
        job.save()
        flags = self.call("get_job_log", inspect_frames=True, **args)
        self.assertIs(flags["neutral_review_gap"], True)
        self.assertIs(flags["neutral_play_gap"], False)
        self.assertIs(flags["neutral_caption_sensitive"], True)
        usage["1"]["neutral_caption_defeat"] = 1
        job.save()
        self.assertNotIn("neutral_caption", self.call("get_job_log", inspect_frames=True, **args))
        self.assertEqual((data["caption_id"], data["caption_gap"], data["incidents"]), (row.pk, True, []))
        self.assertEqual(self.rpc(name="get_job_screenshot", **ref).json()["result"]["content"][0]["type"], "image")
        self.call("replay_test_frame", inspect_outcome=True, error=True, **ref)
        row.created = job.created - timedelta(seconds=1)
        row.save()
        self.call("get_job_screenshot", error=True, **ref)

    def test_outcome_replay_is_scoped_opt_in_and_never_returns_text(self):
        import cv2 as cv
        import numpy as np

        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, detail={"id": "grass"})
        image = cv.imencode(".jpg", np.zeros((1200, 540, 3), np.uint8))[1].tobytes()
        result, loss, menu = [job.screen_incidents.create(phase=p, screenshot=image)
                              for p in ("results", "loss_return", "event_run")]
        job.save()
        args = dict(job_id=str(job.pk), incident_id=result.pk)
        with (patch("drapo.linux_ocr.single_line") as read,
              patch("portal.screen_log._resource_anchor", side_effect=[("PRIVATE",), None, ValueError(), None]) as anchor,
              patch("portal.diagnostic_image.image_safety") as safety):
            self.call("replay_test_frame", **args, inspect_outcome=True, error=True)
            self.grant.job_ids = [str(job.pk)]
            self.grant.save()
            self.call("get_job_log", job_id=str(job.pk), inspect_frames=True)
            self.call("replay_test_frame", **args)
            for change in (dict(incident_id=menu.pk), dict(reference_incident_id=menu.pk),
                           dict(compare_stage_id="scan-" + "a"*24)):
                self.call("replay_test_frame", **(args | change), inspect_outcome=True, error=True)
            read.assert_not_called()
            anchor.assert_not_called()
            anchors = iter((True, False, None, False))
            win, lose = ("DUNGEON CLEAR!!", .9), ("GAME OVER", .9)
            read.side_effect = [win, ("Quest Clear", .85), None, None,
                                ("PRIVATE CLEAR", .99), None, lose, lose,
                                win, win, lose, None, win, None, None, win]
            for incident, gray, contrast, angled_gray, angled_contrast, verdict in (
                    (result, "clear", "clear", "unknown", "unknown", "clear"),
                    (loss, "unknown", "unknown", "defeat", "defeat", "defeat"),
                    (loss, "clear", "clear", "defeat", "unknown", "unknown"),
                    (result, "clear", "unknown", "unknown", "clear", "unknown")):
                data = self.call("replay_test_frame", job_id=str(job.pk), incident_id=incident.pk, inspect_outcome=True)
                expected = next(anchors)
                if expected is None:
                    self.assertNotIn("resource_anchor", data["outcome"])
                else:
                    self.assertIs(data["outcome"].pop("resource_anchor"), expected)
                self.assertGreaterEqual(data["outcome"].pop("elapsed_ms"), 0)
                reward = data["outcome"].pop("rewards")
                self.assertGreaterEqual(reward.pop("elapsed_ms"), 0)
                self.assertEqual(reward, dict(panel=False, complete=False))
                self.assertEqual(data["outcome"].pop("button_current_only"), "unavailable")
                self.assertIs(data["outcome"].pop("results_seen"), False)
                self.assertIs(data["outcome"].pop("alternate_next_current_only"), False)
                self.assertIs(data["outcome"].pop("central_next_current_only"), False)
                self.assertIs(data["outcome"].pop("next_after_results_current_only"), False)
                self.assertEqual(data["outcome"].pop("next_after_results_position"), "unavailable")
                self.assertEqual(data["outcome"].pop("caption_direction"), "none")
                self.assertIs(data["outcome"].pop("caption_qualified"), False)
                self.assertEqual(data, dict(outcome=dict(gray=gray, contrast=contrast, angled_gray=angled_gray,
                                                        angled_contrast=angled_contrast, verdict=verdict)))
            result.created = job.created - timedelta(seconds=1)
            result.save()
            self.call("replay_test_frame", **args, inspect_outcome=True, error=True)
            job.active = True
            job.save()
            self.call("replay_test_frame", job_id=str(job.pk), incident_id=loss.pk, inspect_outcome=True, error=True)
            self.assertEqual(read.call_count, 16)
            self.assertFalse(any(c.kwargs.get("strict") for c in read.call_args_list))
            safety.assert_not_called()

    def test_current_button_uses_only_own_active_templates_and_same_edge_for_next_menu(self):
        import numpy as np
        from .models import Knowledge
        from .replay_frame import _current_button

        self.t.provider = "vmos"
        self.t.signature = b"tag"
        self.t.handover["vmos"] = dict(installed_code=4)
        image = np.zeros((1200, 540, 3), np.uint8)

        def add(tenant, version, cue, label, dest):
            row = tenant.transitions.create(game_version=version, scope="g:test", action="tap",
                                            cue=cue, successor=dest, vector=b"")
            Knowledge.objects.create(transition=row, target=label, template=b"template")

        with patch("portal.vmos_route.V08Identity") as identity, patch(
                "portal.visual_memory.Memory._scopes", return_value=("g:test", "private")), patch(
                "portal.settlement.match_target", return_value=((250, 900), "")) as match:
            identity.return_value.owns.return_value = False
            self.assertEqual(_current_button(self.t, image), ("unavailable", None, None))
            identity.return_value.owns.return_value = True
            add(self.other, "4", "a", "次へ", "menu")
            add(self.t, "3", "b", "次へ", "menu")
            self.assertEqual(_current_button(self.t, image), ("missing", None, None))
            match.assert_not_called()
            add(self.t, "4", "c", "次へ", "#other")
            add(self.t, "4", "d", "other", "menu")
            self.assertEqual(_current_button(self.t, image), ("next", None, None))
            add(self.t, "4", "e", "次へ", "menu")
            self.assertEqual(_current_button(self.t, image), ("next_menu", None, "other_label"))
            self.t.transitions.exclude(cue="e").delete()
            match.return_value = (735, 940), ""
            with patch("portal.settlement.bounds", return_value=(610, 919, 860, 960)):
                self.assertEqual(_current_button(self.t, image), ("next_menu", "shifted", None))
                add(self.t, "4", "f", "次へ", "#" + "a"*23)
                self.assertEqual(_current_button(self.t, image), ("next_menu", "shifted", None))
                match.return_value = (735, 800), ""
                self.assertEqual(_current_button(self.t, image), ("next_menu", None, "geometry"))
                match.return_value = (735, 940), ""
                add(self.t, "4", "g", "次へ", "#other")
                self.assertEqual(_current_button(self.t, image), ("next_menu", None, "other_destination"))
                add(self.t, "4", "h", "", "menu")
                self.assertEqual(_current_button(self.t, image), ("next_menu", None, "blank_label"))
                with patch("portal.game_memory.hints_enabled", return_value=False):
                    self.assertEqual(_current_button(self.t, image), ("next_menu", None, "disabled"))
            self.t.transitions.exclude(cue__in=("e", "f")).delete()
            with patch("portal.settlement.bounds", return_value=(380, 910, 620, 960)):
                match.return_value = (500, 935), ""
                self.assertEqual(_current_button(self.t, image), ("next_menu", "central", None))
                match.return_value = (500, 900), ""
                self.assertEqual(_current_button(self.t, image), ("next_menu", None, "geometry"))
                self.t.transitions.filter(cue="e").delete()
                match.return_value = (500, 935), ""
                self.assertEqual(_current_button(self.t, image), ("next", None, None))
            match.return_value = None, "ambiguous"
            self.assertEqual(_current_button(self.t, image), ("ambiguous", None, None))

    def test_replay_scores_one_caption_and_checks_the_full_result_panel(self):
        import cv2 as cv
        import numpy as np
        from .replay_frame import replay_outcome

        raw = cv.imencode(".jpg", np.zeros((1200, 540, 3), np.uint8))[1].tobytes()
        flat, angled = np.zeros((50, 444), np.uint8), np.zeros((88, 472), np.uint8)
        with (patch("portal.vmos_panels.caption_candidate") as candidates,
              patch("portal.diagnostic_image.recognize") as recognize,
              patch("portal.vmos_panels.same", side_effect=[True, True, True, False] * 2 + [True] * 15),
              patch("portal.vmos_panels._reward_deltas", return_value=None),
              patch("portal.replay_frame._current_button") as button,
              patch("drapo.linux_ocr.single_line") as read):
            defeat = ("GAME OVER", .9)
            views = [None, None, defeat, defeat]
            read.side_effect = views * 3 + [defeat, defeat, None, None] + views * 2
            recognize.side_effect = [[dict(text="CPU!"), dict(text="@"), dict(text="!")], [dict(text="CPU user@example.com")],
                                     [dict(text="CPU")], ValueError("private")]
            safety = iter(("symbol_only", "sensitive", "safe", None, None))
            qualified = iter((False, False, True, None, False))
            for score, direction, verdict, seen, position in ((.8, "angled", "defeat", False, "shifted"),
                                                              (.8, "angled", "defeat", False, None),
                                                              (.8, "angled", "defeat", True, "central"),
                                                              (.8, "angled", "defeat", True, "shifted"),
                                                              (.7, "flat", "unknown", True, None)):
                button.return_value = ("next_menu", position, None if position else "geometry")
                candidates.return_value = [(.7, flat), (score, angled)]
                row = replay_outcome(raw, self.t)
                self.assertIs(row["caption_qualified"], next(qualified))
                expected = next(safety)
                if expected is None:
                    self.assertNotIn("caption_safety", row)
                else:
                    self.assertEqual(row["caption_safety"], expected)
                self.assertNotIn("example.com", json.dumps(row))
                self.assertNotIn("private", json.dumps(row))
                self.assertTrue(row["rewards"]["panel"])
                self.assertIs(row["results_seen"], seen)
                self.assertIs(row["alternate_next_current_only"], bool(position) and not seen)
                self.assertIs(row["central_next_current_only"], position == "central" and seen)
                self.assertIs(row["next_after_results_current_only"], False)
                self.assertEqual(row["next_after_results_position"], "unavailable")
                self.assertEqual(row.get("alternate_next_rejection"), None if seen or position else "geometry")
                self.assertEqual((row["caption_direction"], row["caption_score"], row["caption_verdict"]),
                                 (direction, score, verdict))
            self.assertEqual(read.call_count, 24)
            self.assertEqual(recognize.call_count, 4)
            self.assertEqual(button.call_count, 5)

    def test_caption_qualification_requires_same_words_pixels_and_strict_opposite_read(self):
        import cv2 as cv
        import numpy as np
        from .replay_frame import replay_outcome

        raw = cv.imencode(".jpg", np.zeros((1200, 540, 3), np.uint8))[1].tobytes()
        flat, angled = np.zeros((50, 444), np.uint8), np.zeros((88, 472), np.uint8)
        win, quest, loss = ("DUNGEON CLEAR!", .9), ("QUEST CLEAR", .9), ("GAME OVER", .9)
        for case, expected in (("safe", True), ("strong", True), ("weak", False), ("missing_hud_loss", False),
                               ("mixed", False), ("wrong_pixels", False), ("opposed", False), ("timeout", None)):
            defeat = case == "missing_hud_loss"
            verdict = "defeat" if defeat else "clear"
            safety = "hud_unreadable" if case in ("strong", "weak", "missing_hud_loss") else "safe"
            word = quest if case == "strong" else win
            views = [None, None, loss, loss] if defeat else [word, quest if case == "mixed" else word, None, None]
            band = angled if defeat else flat + int(case == "wrong_pixels")
            opposite = {"opposed": loss, "timeout": ValueError("private")}.get(case)
            with (self.subTest(case=case), patch("portal.diagnostic_image.image_safety", return_value=safety),
                  patch("portal.vmos_panels.caption_candidate", return_value=[(.8, band)]),
                  patch("drapo.skills.SkillReader") as reader,
                  patch("drapo.linux_ocr.single_line", side_effect=views + views[:2] + [None, opposite]) as read):
                reader.return_value.battle_indicators.return_value = dict(sp_label=.99, cpu_seats=1 if case == "weak" else 2)
                row = replay_outcome(raw, self.t)
                self.assertEqual((row["verdict"], row["caption_verdict"], row["caption_safety"]), (verdict, verdict, safety))
                self.assertIs(row["caption_qualified"], expected)
                self.assertEqual(read.call_count, 4 if defeat else 6 if case in ("mixed", "wrong_pixels") else 8)
                for call in read.call_args_list:
                    self.assertIs(call.kwargs["strict"], True)
                self.assertNotIn("private", json.dumps(row))

    def test_caption_initial_timeout_preserves_loose_verdict_without_qualifying_empty_reads(self):
        from subprocess import TimeoutExpired
        import cv2 as cv
        import numpy as np
        from .replay_frame import replay_outcome

        raw = cv.imencode(".jpg", np.zeros((1200, 540, 3), np.uint8))[1].tobytes()
        flat = np.zeros((50, 444), np.uint8)
        clear = ("DUNGEON CLEAR", .9)
        with (patch("portal.vmos_panels.caption_candidate", return_value=[(.8, flat)]),
              patch("portal.diagnostic_image.image_safety", return_value="safe"),
              patch("drapo.linux_ocr.single_line") as read):
            read.side_effect = [TimeoutExpired("private", 1), clear, clear, None, None]
            row = replay_outcome(raw, self.t)
            self.assertEqual((row["gray"], row["contrast"], row["verdict"], row["caption_verdict"]), ("clear",) * 4)
            self.assertEqual(row["caption_safety"], "safe")
            self.assertIsNone(row["caption_qualified"])
            self.assertNotIn("private", json.dumps(row))
            self.assertEqual([c.kwargs.get("strict", False) for c in read.call_args_list], [True] + [False] * 4)
            read.reset_mock()
            read.side_effect = [None] * 4
            row = replay_outcome(raw, self.t)
            self.assertEqual(row["caption_verdict"], "unknown")
            self.assertIs(row["caption_qualified"], False)
            self.assertEqual([c.kwargs.get("strict") for c in read.call_args_list], [True] * 4)

    def test_non_reward_button_is_only_a_current_location(self):
        import cv2 as cv
        import numpy as np
        from .replay_frame import replay_outcome

        raw = cv.imencode(".jpg", np.zeros((1200, 540, 3), np.uint8))[1].tobytes()
        with (patch("portal.replay_frame._current_button") as button,
              patch("drapo.linux_ocr.single_line", return_value=None)):
            for position in ("central", "shifted", None):
                button.return_value = ("next_menu", position, None if position else "geometry")
                row = replay_outcome(raw, self.t)
                self.assertFalse(row["rewards"]["panel"])
                self.assertEqual(row["button_current_only"], "unavailable")
                self.assertNotIn("alternate_next_rejection", row)
                self.assertIs(row["central_next_current_only"], False)
                self.assertIs(row["alternate_next_current_only"], False)
                self.assertIs(row["next_after_results_current_only"], bool(position))
                self.assertEqual(row["next_after_results_position"], position or "unavailable")
            self.assertEqual(button.call_count, 3)

    def test_reward_replay_requires_all_fields_and_never_reports_totals(self):
        import numpy as np
        from .vmos_panels import reward_evidence

        image = np.zeros((1200, 540, 3), np.uint8)
        with patch("portal.vmos_panels.same", return_value=True), patch("portal.vmos_panels._reward_digits") as read:
            for xp, gold, kind in ((7, 61, "increased"), (0, 0, "unchanged"), (0, 4, "mixed"), (-1, -2, "decreased")):
                read.side_effect = [100, 100, 100+xp, 100+xp, 360, 360, 360+gold, 360+gold]
                self.assertEqual(reward_evidence(image), dict(panel=True, complete=True, change=kind,
                                                              xp_delta=xp, gold_delta=gold))
            for final in (None, 370):
                read.side_effect = [100, 100, 107, 107, 360, 360, 371, final]
                self.assertEqual(reward_evidence(image), dict(panel=True, complete=False))

    def test_scope_exposes_only_authorized_stages_without_starting(self):
        self.grant.stage_ids = ["grass", "old-stage"]
        self.grant.save()
        self.t.provider = "vmos"
        self.t.handover["pool"] = {"bound": True}
        self.t.save()
        with patch("portal.dispatch.wake") as wake:
            result = self.call("get_test_scope")
        self.assertEqual([s["id"] for s in result["stages"]], ["grass"])
        self.assertEqual(result["missing"], ["old-stage"])
        self.assertFalse(result["original_device_available"])
        self.assertFalse(result["automatic_pool"])
        self.assertEqual(result["rounds"], 3)
        self.assertNotIn("device", result)
        wake.assert_not_called()
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.used_rounds, 0)

    def test_stage_history_uses_only_closed_runs_within_the_grant(self):
        self.grant.stage_ids = ["grass"]
        self.grant.save()
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                 result="error", detail={"id": "grass"})
        self.assertFalse(self.call("get_test_scope")["stages"][0]["previous_job"])
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        self.assertTrue(self.call("get_test_scope")["stages"][0]["previous_job"])
        job.active = True
        job.result = "running"
        job.save()
        self.assertFalse(self.call("get_test_scope")["stages"][0]["previous_job"])

    def test_dispatch_scope_requires_current_consent_without_exposing_it(self):
        from .pool_api import new_pool

        pool = dict(new_pool(self.owner), saved=True, bound=True)
        self.t.provider, self.t.signature = "vmos", b"verified"
        self.t.handover["pool"] = pool
        self.t.save()
        self.grant.pool_grant = pool["grant"]
        self.grant.save()
        scope = self.call("get_test_scope")
        self.assertTrue(scope["automatic_pool"])
        self.assertNotIn(pool["grant"], str(scope))
        self.t.pool["grant"] = "changed"
        self.t.save()
        self.assertFalse(self.call("get_test_scope")["automatic_pool"])

    def interrupted_run(self):
        from .pool_api import new_pool

        stale = timezone.now() - timedelta(minutes=3, seconds=1)
        slot_id = uuid4()
        self.t.provider, self.t.device, self.t.signature = "vmos", "v08", b"role"
        self.t.handover = dict(pool=dict(new_pool(self.owner), saved=True, bound=True), vmos=dict(assigned="v08"))
        self.t.save()
        self.grant.pool_grant = self.t.pool["grant"]
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", result="running", execution="worker",
                                 created=stale - timedelta(minutes=1),
                                 options=dict(testRun=True, pool=self.grant.pool_grant, slot=str(slot_id), revision=self.t.revision),
                                 detail=dict(id="grass", phase="battle", done=0, count=1, usage={"1": {"micro_usd": 93}}))
        Job.objects.filter(pk=job.pk).update(updated=stale)
        job.updated = stale
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        slot = PoolSlot.objects.create(pk=slot_id, sponsor=self.owner, tenant=self.t, job=job, device=self.t.device,
                                       state="busy", days=1, price=100, sku=13, template="base")
        row, _ = Dispatch.objects.update_or_create(pk=1, defaults=dict(execution=job.execution, updated=stale))
        self.wake = self.enterContext(patch("portal.dispatch.wake"))
        return job, slot, row

    def test_close_and_resume_are_separate_and_never_dispatch(self):
        job, slot, row = self.interrupted_run()
        tool, key = "resolve_interrupted_test_run", str(job.pk)
        self.call(tool, job_id=key, step="resume", error=True)
        result = self.call(tool, job_id=key, step="close")
        self.assertIs(result["evidence_incomplete"], True)
        self.assertEqual((result["job_id"], result["active"], result["result"], result["phase"]),
                         (key, False, "error", "paused"))
        row.refresh_from_db()
        self.t.refresh_from_db()
        slot.refresh_from_db()
        self.assertEqual(row.execution, "")
        self.assertTrue(self.t.pool["paused"])
        self.assertIsNone(self.t.device)
        self.assertEqual((slot.state, slot.job_id, slot.tenant_id), ("quarantined", None, None))
        self.call(tool, job_id=key, step="close", error=True)
        self.call(tool, job_id=key, step="resume")
        self.call(tool, job_id=key, step="resume", error=True)
        self.t.refresh_from_db()
        slot.refresh_from_db()
        job.refresh_from_db()
        self.assertFalse(self.t.pool["paused"])
        self.assertEqual((slot.state, slot.job_id, slot.tenant_id), ("quarantined", None, None))
        self.assertEqual((job.active, job.result, job.detail["usage"]), (False, "error", {"1": {"micro_usd": 93}}))
        self.assertEqual(Job.objects.count(), 1)
        self.wake.assert_not_called()

    def test_interrupted_close_requires_exclusive_stale_execution_and_current_consent(self):
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        job, slot, row = self.interrupted_run()
        tool = "resolve_interrupted_test_run"
        args = dict(job_id=str(job.pk), step="close")
        self.assertEqual(self.rpc(token=read, name=tool, **args).status_code, 401)
        self.assertTrue(self.rpc(name=tool, job_id=str(job.pk), step="restart").json()["result"]["isError"])
        self.call(tool, job_id=str(uuid4()), step="close", error=True)
        now = timezone.now()
        for obj, fields in ((job, dict(actor_id=self.u.pk)), (job, dict(updated=now)), (row, dict(updated=now)),
                            (row, dict(execution="another")), (row, dict(inventory_pending=True)),
                            (slot, dict(state="idle")), (job, dict(options=dict(job.options, testRun=False))),
                            (self.grant, dict(pool_grant="stale")), (self.t, dict(revision=self.t.revision + 1)),
                            (self.t, dict(handover=dict(self.t.handover, pool=dict(self.t.pool, automatic=False)))),
                            (self.t, dict(handover=dict(self.t.handover, pool=dict(self.t.pool, paused=True))))):
            with self.subTest(model=type(obj).__name__, fields=list(fields)):
                record = type(obj).objects.filter(pk=obj.pk)
                record.update(**fields)
                self.call(tool, error=True, **args)
                record.update(**{k: getattr(obj, k) for k in fields})
        other = Job.objects.create(tenant=self.other, actor=self.owner, action="run")
        self.call(tool, error=True, **args)
        other.delete()
        MasterImage.objects.update_or_create(pk=1, defaults=dict(state="running"))
        self.call(tool, error=True, **args)
        self.assertTrue(Job.objects.filter(pk=job.pk, active=True, result="running").exists())
        self.assertTrue(PoolSlot.objects.filter(pk=slot.pk, job=job, state="busy").exists())
        self.grant.expires = now
        self.grant.save()
        self.assertEqual(self.rpc(name=tool, **args).status_code, 401)
        self.wake.assert_not_called()

    def test_resume_rejects_changed_revision_and_later_manual_pause(self):
        job, _, _ = self.interrupted_run()
        tool, key = "resolve_interrupted_test_run", str(job.pk)
        self.call(tool, job_id=key, step="close")
        self.t.refresh_from_db()
        revision = self.t.revision
        self.t.revision += 1
        self.t.save()
        self.call(tool, job_id=key, step="resume", error=True)
        self.t.revision = revision
        self.t.save()
        Audit.objects.create(tenant=self.t, who=self.owner.username, event="暫停自動管理")
        self.call(tool, job_id=key, step="resume", error=True)
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.wake.assert_not_called()

    def paused_navigation(self):
        from .pool_api import new_pool

        slot_id, expires = uuid4(), timezone.now() + timedelta(hours=2)
        lease = dict(assigned="v08", order="dp" + slot_id.hex, template="base", batch="test",
                     expires=expires.isoformat(), days=1, price=100, sku=13, submitted=True,
                     clone_sent=True, restored=True, transfer_sent=True, transfer_confirmed=True, verified=True)
        self.t.provider, self.t.device, self.t.label, self.t.signature = "vmos", "v08", "phone", b"role"
        self.t.handover = dict(pool=dict(new_pool(self.owner), saved=True, bound=True, paused=True), vmos=lease)
        self.t.save()
        source = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                    execution="worker", result="incomplete",
                                    detail=dict(id="grass", phase="paused", count=1, done=0, sent=0,
                                                verified=0, victories=0, usage={"1": {"navigation": 1}}))
        ScreenIncident.objects.create(job=source, phase="menu", decisions=[
            dict(model="local", action="stop", outcome="failed", reason="timeout")])
        slot = PoolSlot.objects.create(pk=slot_id, tenant=self.t, sponsor=self.owner, device=self.t.device,
                                       state="idle", expires=expires, receipt=lease, days=1, price=100,
                                       sku=13, template="base")
        source.save(update_fields=["updated"])
        self.grant.pool_grant = self.t.pool["grant"]
        self.grant.job_ids = [str(source.pk)]
        self.grant.save()
        self.enterContext(patch("portal.dispatch.check_heartbeat"))
        self.wake = self.enterContext(patch("portal.dispatch.wake"))
        return slot, dict(job_id=str(source.pk), stage_id="grass", nonce=str(uuid4()))

    def test_scope_proves_only_the_original_idle_verified_device_with_fresh_salt(self):
        from .vmos import device_digest

        slot, retry = self.paused_navigation()
        self.t.pool["paused"] = False
        self.t.device = slot.device = "vmos-" + "d" * 64
        self.t.handover["vmos"]["assigned"] = slot.receipt["assigned"] = slot.device
        self.t.save()
        slot.save()
        self.assertNotIn("device_proof", self.call("get_test_scope"))
        self.grant.sync_role = True
        self.grant.pool_grant = "changed"
        self.grant.save()
        self.assertNotIn("device_proof", self.call("get_test_scope"))
        self.grant.pool_grant = self.t.pool["grant"]
        self.grant.save()
        first, second = self.call("get_test_scope"), self.call("get_test_scope")
        self.call("get_test_scope", error=True, calendar_job_id=retry["job_id"])
        proof = first["device_proof"]
        self.assertRegex(proof["salt"], r"^[0-9a-f]{32}$")
        self.assertEqual(proof, dict(salt=proof["salt"], digest=device_digest(proof["salt"], slot.device)))
        self.assertNotEqual(proof["salt"], second["device_proof"]["salt"])
        self.assertNotEqual(proof["digest"], second["device_proof"]["digest"])
        self.assertNotIn(slot.device, str(first))
        self.assertNotIn(slot.receipt["order"], str(first))
        active = Job.objects.create(tenant=self.t, actor=self.owner, action="sync")
        self.assertNotIn("device_proof", self.call("get_test_scope"))
        active.active = False
        active.save()
        slot.receipt["verified"] = False
        slot.save()
        self.t.handover["vmos"]["verified"] = False
        self.t.save()
        self.assertNotIn("device_proof", self.call("get_test_scope"))
        self.wake.assert_not_called()

    def paused_calendar(self):
        from .models import PoolCredential
        from .tests import synthetic_identity

        slot, retry = self.paused_navigation()
        self.t.device = None
        self.t.handover.pop("vmos")
        self.t.signature = synthetic_identity().raw
        self.t.save()
        PoolCredential.objects.create(tenant=self.t, account_tag="a"*64, sealed=b"synthetic")
        origin = retry["job_id"]
        source = Job.objects.get(pk=origin)
        source.action = "events"
        source.detail = dict(requestedAction="events", id="grass", phase="paused", count=1, done=0)
        source.screen_incidents.update(phase="login")
        source.save()
        check = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", active=False, result="incomplete",
                                   execution="worker", detail=dict(recheckTransfer=origin, phase="paused", done=0))
        slot.device, slot.tenant, slot.state = "vmos-" + "d"*64, None, "quarantined"
        slot.receipt.update(assigned=slot.device, transfer_ack_sent=True, download_sent=True, verified=False)
        slot.save()
        for job, events in (
            (source, ("只核對已提交的原訂單，不再租機", "已核對並綁定 VMOS 子機", "將已核對 VMOS 備份還原至本訂單子機",
                      "VMOS 子機還原完成", "向日版遊戲送出一次 VMOS 引繼")),
            (check, ("接續原機，禁止新租及還原", "準備確認一次已核對的遊戲引繼完成提示", "遊戲確認引繼完成",
                     "確認一次已核對的遊戲資源下載")),
        ):
            for event in events:
                audit = Audit.objects.create(who=self.owner.username, tenant=self.t, event=event, note=slot.pk.hex[:6])
                Audit.objects.filter(pk=audit.pk).update(at=job.created)
        check.save(update_fields=["updated"])
        self.grant.sync_role = self.grant.scan_events = True
        self.grant.job_ids.append(str(check.pk))
        self.grant.save()
        return slot, origin

    def test_calendar_scope_only_proves_the_paused_downloaded_original(self):
        from .vmos import device_digest

        slot, origin = self.paused_calendar()
        ordinary = self.call("get_test_scope")
        self.assertFalse(ordinary["automatic_pool"])
        self.assertFalse(ordinary["original_device_available"])
        self.assertNotIn("device_proof", ordinary)
        self.assertNotIn("calendar_device_proof", ordinary)
        self.assertNotIn("login_device_proof", ordinary)
        self.assertNotIn("login_prompts", ordinary)
        proofs = []
        for _ in range(2):
            scope = self.call("get_test_scope", calendar_job_id=origin)
            self.assertEqual(set(scope), {"calendar_device_proof"})
            proof = scope["calendar_device_proof"]
            self.assertRegex(proof["salt"], r"^[0-9a-f]{32}$")
            self.assertEqual(proof, dict(salt=proof["salt"], digest=device_digest(proof["salt"], slot.device)))
            proofs.append(proof)
        self.assertNotEqual(proofs[0]["salt"], proofs[1]["salt"])
        self.assertNotEqual(proofs[0]["digest"], proofs[1]["digest"])
        self.assertEqual(Job.objects.filter(tenant=self.t).count(), 2)
        slot.refresh_from_db()
        self.assertEqual(slot.state, "quarantined")
        self.assertNotIn("login_prompts", slot.receipt)
        self.wake.assert_not_called()

    def test_login_scope_reads_only_the_original_after_bonus_without_resuming(self):
        from .vmos import device_digest

        slot, origin = self.paused_calendar()
        self.call("get_test_scope", error=True, login_job_id=origin)
        self.call("get_test_scope", error=True, calendar_job_id=origin, login_job_id=origin)
        receipt = dict(slot.receipt, login_prompts=["bonus", "ticket"])
        PoolSlot.objects.filter(pk=slot.pk).update(receipt=receipt)
        self.call("get_test_scope", error=True, calendar_job_id=origin)
        self.call("get_test_scope", error=True, calendar_job_id=origin, login_job_id=origin)
        salts = set()
        for _ in range(2):
            scope = self.call("get_test_scope", login_job_id=origin)
            salt = scope["login_device_proof"]["salt"]
            self.assertRegex(salt, r"^[0-9a-f]{32}$")
            self.assertEqual(scope, dict(login_device_proof=dict(salt=salt, digest=device_digest(salt, slot.device)),
                                         login_prompts=["bonus", "ticket"]))
            salts.add(salt)
        self.assertEqual(len(salts), 2)
        ordinary = self.call("get_test_scope")
        self.assertFalse(ordinary["automatic_pool"])
        self.assertTrue({"login_prompts", "calendar_device_proof", "login_device_proof", "device_proof"}.isdisjoint(ordinary))
        slot.refresh_from_db()
        self.t.refresh_from_db()
        self.assertEqual(slot.receipt, receipt)
        self.assertEqual(slot.state, "quarantined")
        self.assertTrue(self.t.pool["paused"])
        self.assertEqual(self.t.jobs.count(), 2)
        self.wake.assert_not_called()

    def test_login_scope_rejects_invalid_prompts_and_changed_authority(self):
        slot, origin = self.paused_calendar()
        rows = PoolSlot.objects.filter(pk=slot.pk)
        for prompts in ([], ["notice"], ["bonus", "bonus"], ["bonus", "unknown"], ["bonus", {}], "bonus"):
            rows.update(receipt=dict(slot.receipt, login_prompts=prompts))
            self.call("get_test_scope", error=True, login_job_id=origin)
        rows.update(receipt=dict(slot.receipt, login_prompts=["bonus"]))
        self.assertEqual(self.call("get_test_scope", login_job_id=origin)["login_prompts"], ["bonus"])
        for value in (str(uuid4()), self.grant.job_ids[-1]):
            self.call("get_test_scope", error=True, login_job_id=value)
        for value in (None, True, "not-a-uuid"):
            self.assertTrue(self.rpc(name="get_test_scope", login_job_id=value).json()["result"]["isError"])
        MCPTestGrant.objects.filter(pk=self.grant.pk).update(sync_role=False)
        self.call("get_test_scope", error=True, login_job_id=origin)
        MCPTestGrant.objects.filter(pk=self.grant.pk).update(sync_role=True)
        Job.objects.create(tenant=self.t, actor=self.owner, action="sync")
        self.call("get_test_scope", error=True, login_job_id=origin)
        self.wake.assert_not_called()

    def test_calendar_scope_denies_other_jobs_changed_consent_busy_or_spent_device(self):
        slot, origin = self.paused_calendar()
        args = dict(calendar_job_id=origin)
        for value in (str(uuid4()), self.grant.job_ids[-1]):
            self.call("get_test_scope", error=True, calendar_job_id=value)
        for value in (None, False, "not-a-uuid"):
            self.assertTrue(self.rpc(name="get_test_scope", calendar_job_id=value).json()["result"]["isError"])
        for key, value in (("sync_role", False), ("scan_events", False), ("pool_grant", "changed")):
            MCPTestGrant.objects.filter(pk=self.grant.pk).update(**{key: value})
            self.call("get_test_scope", error=True, **args)
            MCPTestGrant.objects.filter(pk=self.grant.pk).update(**{key: getattr(self.grant, key)})
        for change in (dict(login_prompts=["bonus"]), dict(login_prompts="bonus"), dict(download_sent=False),
                       dict(transfer_confirmed=False), dict(assigned="other")):
            PoolSlot.objects.filter(pk=slot.pk).update(receipt=slot.receipt | change)
            self.call("get_test_scope", error=True, **args)
        PoolSlot.objects.filter(pk=slot.pk).update(device="vmos-invalid", receipt=dict(slot.receipt, assigned="vmos-invalid"))
        self.call("get_test_scope", error=True, **args)
        PoolSlot.objects.filter(pk=slot.pk).update(device=slot.device, receipt=slot.receipt)
        self.assertIn("calendar_device_proof", self.call("get_test_scope", **args))
        Job.objects.create(tenant=self.t, actor=self.owner, action="sync")
        self.call("get_test_scope", error=True, **args)
        self.wake.assert_not_called()

    def verified_test_phone(self):
        slot, retry = self.paused_navigation()
        self.t.pool["paused"] = False
        self.t.device = slot.device = "vmos-" + "d" * 64
        self.t.handover["vmos"]["assigned"] = slot.receipt["assigned"] = slot.device
        self.t.save()
        slot.save()
        return dict(stage_id="grass", nonce=str(uuid4()), rounds=1), retry

    def interrupted_seek(self):
        from . import dispatch
        from .vmos import device_digest

        args, _ = self.verified_test_phone()
        self.grant.sync_role = True
        self.grant.save()
        key = self.call("start_test_run", **args, seek_shortage=True)["job_id"]
        self.grant.refresh_from_db()
        self.wake.reset_mock()
        with transaction.atomic(), patch("portal.cloud_vision.prepare"), patch("portal.pool._can_transfer", return_value=True):
            row = dispatch.lock()
            row.execution = "worker"
            row.save()
            job, = dispatch._claim(row.execution, 1)
        self.assertEqual(str(job.pk), key)
        self.assertEqual(job.options["sameSlot"], job.options["slot"])
        self.assertFalse(job.options["vmosTransfer"] or job.options["rentVmos"])
        self.assertRegex(job.options["grantBinding"], r"^[0-9a-f]{64}$")
        with patch("portal.dispatch.Thread") as thread, patch.object(dispatch, "fail_pool", wraps=dispatch.fail_pool) as fail:
            thread.return_value.start.side_effect = RuntimeError("worker startup failed")
            self.assertIsNone(dispatch._launch(job))
            thread.return_value.start.assert_called_once_with()
            fail.assert_called_once_with(job.pk, row.execution)
        row.execution = ""
        row.save()
        job.refresh_from_db()
        self.t.refresh_from_db()
        slot = PoolSlot.objects.get(state="quarantined")
        self.assertEqual((job.active, job.options, job.result, job.detail["phase"]), (False, {}, "error", "paused"))
        self.assertTrue(self.t.pool["paused"])
        self.assertIsNone(self.t.device)
        proof = device_digest(job.pk.hex, slot.device)
        return job, slot, row, dict(job_id=key, step="reattach", device_proof=proof)

    def test_reattach_only_restores_the_same_phone_and_preserves_failure_evidence(self):
        job, slot, row, args = self.interrupted_seek()
        tool = "resolve_interrupted_test_run"
        original = list(Job.objects.values())
        receipt = slot.receipt
        with patch("portal.pool.allocate", side_effect=AssertionError):
            result = self.call(tool, **args)
            self.call(tool, **args, error=True)
        self.assertEqual((result["job_id"], result["result"], result["evidence_incomplete"]), (str(job.pk), "error", True))
        self.assertNotIn(args["device_proof"], str(result))
        self.assertNotIn(slot.device, str(result))
        self.assertEqual(list(Job.objects.values()), original)
        slot.refresh_from_db()
        self.t.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual((slot.tenant_id, slot.job_id, slot.state, slot.receipt), (self.t.pk, None, "idle", receipt))
        self.assertEqual((self.t.device, self.t.handover["vmos"]), (slot.device, receipt))
        self.assertFalse(self.t.pool["paused"])
        self.assertFalse(row.execution)
        self.assertEqual(PoolSlot.objects.count(), 1)
        self.assertEqual(list(Audit.objects.filter(tenant=self.t, at__gt=job.updated).values_list("event", flat=True)),
                         ["回掛已核對原機"])
        self.assertFalse(Audit.objects.filter(note__contains=args["device_proof"]).exists())
        self.wake.assert_not_called()

    def test_reattach_rejects_invalid_proofs_and_ambiguous_or_started_work(self):
        job, slot, row, args = self.interrupted_seek()
        tool = "resolve_interrupted_test_run"
        schema = next(item["inputSchema"] for item in self.rpc().json()["result"]["tools"] if item["name"] == tool)
        self.assertEqual(set(schema["properties"]), {"job_id", "step", "device_proof"})
        self.assertEqual(set(schema["required"]), {"job_id", "step"})
        self.assertEqual(set(schema["properties"]["step"]["enum"]), {"close", "resume", "reattach"})
        missing = dict(job_id=str(job.pk), step="reattach")
        for invalid in (missing, dict(args, step="resume"), dict(args, step="close"),
                        *(dict(args, device_proof=p) for p in (None, True, "A"*64, "a"*63, "a"*65, "g"*64))):
            response = self.rpc(name=tool, **invalid)
            self.assertTrue(response.json()["result"]["isError"])
            if isinstance(invalid.get("device_proof"), str):
                self.assertNotIn(invalid["device_proof"], response.text)
        with self.assertLogs("fastapi_mcp.server", "ERROR") as logs:
            response = self.rpc(name=tool, **dict(args, device_proof="0"*64))
        self.assertTrue(response.json()["result"]["isError"])
        self.assertNotIn("0"*64, response.text + str(logs.output))
        for obj, change in ((row, dict(execution="worker")), (job, dict(active=True)),
                            (self.grant, dict(sync_role=False)), (self.grant, dict(pool_grant="changed")),
                            (slot, dict(updated=job.created - timedelta(seconds=1))),
                            (slot, dict(updated=job.updated + timedelta(seconds=1))),
                            (slot, dict(receipt=dict(slot.receipt, verified=False))),
                            (job, dict(detail=dict(job.detail, seekShortage=False))),
                            (job, dict(detail=dict(job.detail, usage={"1": {"calls": 1}}))),
                            (job, dict(detail=dict(job.detail, sent=1)))):
            record = type(obj).objects.filter(pk=obj.pk)
            record.update(**change)
            self.call(tool, **args, error=True)
            record.update(**{k: getattr(obj, k) for k in change})
        duplicate = PoolSlot.objects.create(pk=uuid4(), sponsor=self.owner, state="quarantined", days=1, price=100,
                                            sku=13, template="base", expires=slot.expires)
        PoolSlot.objects.filter(pk=duplicate.pk).update(updated=slot.updated)
        self.call(tool, **args, error=True)
        duplicate.delete()
        ScreenIncident.objects.create(job=job, phase="menu")
        self.call(tool, **args, error=True)
        self.grant.expires = timezone.now()
        self.grant.save()
        self.assertEqual(self.rpc(name=tool, **args).status_code, 401)
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertIsNone(self.t.device)
        self.assertTrue(PoolSlot.objects.filter(pk=slot.pk, state="quarantined", tenant=None, job=None).exists())
        self.wake.assert_not_called()

    def test_refill_done_requires_original_unplayed_run_and_can_only_be_claimed_once(self):
        from unittest.mock import Mock
        from . import dispatch

        args, retry = self.verified_test_phone()
        source = Job.objects.get(pk=retry["job_id"])
        source.detail.update(phase="off", workerControl="vmos_session_v1")
        source.save()
        args.update(nonce=str(uuid5(source.request_key, "stp")))
        start = dict(args, refill_done_from=str(source.pk))
        for change in (dict(rounds=2), dict(nonce=str(uuid4())), dict(refill_done_from=str(uuid4())),
                       dict(stage_id="stage2"), dict(video_probe=True), dict(live_video=True),
                       dict(tier_revisit=True), dict(seek_shortage=True)):
            self.call("start_test_run", **dict(start, **change), error=True)
        for change in (dict(sent=1), dict(done=False), dict(usage={"1": {"battle_ms": 1}}),
                       dict(phase="paused"), dict(workerControl=None), dict(refillDone=True)):
            Job.objects.filter(pk=source.pk).update(detail=dict(source.detail, **change))
            self.call("start_test_run", **start, error=True)
        Job.objects.filter(pk=source.pk).update(detail=source.detail)
        PoolSlot.objects.filter(tenant=self.t).update(updated=timezone.now())
        self.call("start_test_run", **start, error=True)
        source.save()
        self.wake.assert_not_called()
        task = self.call("start_test_run", **start)
        self.assertEqual(self.call("start_test_run", **start), task)
        self.call("start_test_run", **args, error=True)
        with transaction.atomic(), patch("portal.cloud_vision.prepare"), patch("portal.pool._can_transfer", return_value=True):
            dispatch.lock()
            job, = dispatch._claim("worker", 1)
        self.assertEqual(job.options["slot"], job.options["sameSlot"])
        self.assertIs(job.options["refillDone"], True)
        self.assertEqual(job.detail["refillDoneFrom"], str(source.pk))
        with patch("portal.dispatch.Thread"):
            runner, _ = dispatch._launch(job)
        runner.updates = Mock()
        runner.updates.get.return_value = ("end", {}, {}, {})
        with patch("portal.jobs.Thread"), patch("portal.jobs.persist"), patch("django.db.connections.close_all"):
            jobs.execute(job, runner, job.detail)
        self.assertEqual(runner.refill_done_from, str(source.pk))
        self.assertFalse(getattr(runner, "seek_shortage", False))
        job.refresh_from_db()
        self.assertIs(job.options["refillClaimed"], True)
        self.assertFalse(jobs.valid_run_modes(job))
        job.active, job.options, job.result = False, {}, "incomplete"
        job.save()
        self.assertEqual(self.call("start_test_run", **start)["job_id"], str(job.pk))
        self.call("start_test_run", **dict(start, refill_done_from=str(uuid4())), error=True)
        self.call("start_test_run", **args, error=True)
        self.call("retry_test_run", **dict(retry, job_id=str(job.pk)), error=True)
        self.wake.assert_called_once()

    def test_refill_continuation_checks_every_uninterrupted_unsent_parent(self):
        args, retry = self.verified_test_phone()
        root = Job.objects.get(pk=retry["job_id"])
        root.detail.update(phase="off", workerControl="vmos_session_v1")
        root.save()
        slot = PoolSlot.objects.get(tenant=self.t)
        decision = dict(model="local", action="stop", outcome="failed", reason="menu_unverified", called=False)
        parent = root
        history = []
        for reason in ("未能核實唯一的回體完成提示。", "關卡或回體提示已改變。", "未能核實首次回體提示，沒有重試。"):
            data = dict(root.detail, refillDone=True, refillDoneFrom=str(parent.pk), worker_version="a"*64,
                        routes={"local": 1, "recovery": 1}, usage={"0": {}, "1": {"nav_menu_wait_window": 1}},
                        message=reason)
            parent = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="incomplete",
                                        execution="worker", request_key=uuid5(parent.request_key, "stp"), detail=data)
            self.grant.job_ids.append(str(parent.pk))
            incident = ScreenIncident.objects.create(job=parent, phase="menu", decisions=[decision])
            slot.save()
            parent.save()
            history.append((parent, incident))
        self.grant.save()
        args.update(refill_done_from=str(parent.pk), nonce=str(uuid5(parent.request_key, "stp")))
        middle, incident = history[1]
        for change in (dict(message="回體提示核對期間畫面中斷，沒有重試。"), dict(message="未確認完成提示已關閉，沒有重按。"),
                       dict(message="未知"), dict(refillDoneFrom=str(root.pk)), dict(operatorReceipt={}),
                       dict(routes={"agentInputs": 1}), dict(usage={"1": {"calls": 1}}), dict(verified=1)):
            Job.objects.filter(pk=middle.pk).update(detail=dict(middle.detail, **change))
            self.call("start_test_run", **args, error=True)
        Job.objects.filter(pk=middle.pk).update(detail=middle.detail)
        for obj, change in ((incident, dict(attempts=1)), (incident, dict(decisions=[dict(decision, called=True)])),
                            (incident, dict(decisions=[decision, decision])), (incident, dict(phase="battle")),
                            (middle, dict(request_key=uuid4())), (root, dict(detail=dict(root.detail, sent=1))),
                            (self.grant, dict(job_ids=self.grant.job_ids[:2]+self.grant.job_ids[3:]))):
            rows = type(obj).objects.filter(pk=obj.pk)
            rows.update(**change)
            self.call("start_test_run", **args, error=True)
            rows.update(**{k: getattr(obj, k) for k in change})
        self.wake.assert_not_called()
        task = self.call("start_test_run", **args)
        self.assertEqual(self.call("start_test_run", **args), task)
        self.call("start_test_run", **dict(args, nonce=str(uuid4())), error=True)
        self.assertEqual(Job.objects.get(pk=task["job_id"]).detail["refillDoneFrom"], str(parent.pk))
        self.assertEqual(Job.objects.filter(tenant=self.t, result="incomplete").count(), len(history)+1)
        self.wake.assert_called_once()

    def test_refill_dismissal_requires_one_unexecuted_proposal_and_matching_cost(self):
        from drapo.trial import REFILL_DISMISSALS
        from drapo.vision_agent import MODEL

        args, retry = self.verified_test_phone()
        root = Job.objects.get(pk=retry["job_id"])
        root.detail.update(phase="off", workerControl="vmos_session_v1")
        root.save()
        proposal = dict(model=MODEL, action="tap", outcome="proposed", called=True, reason="", target_box_supplied=True,
                        frame_ids=[17], frame_ages_ms=[0], cost=.012339, input_tokens=2223, elapsed_ms=6726)
        stop = dict(model="local", action="stop", outcome="failed", reason="menu_unverified", called=False)
        usage = dict(calls=1, navigation=1, images_sent=1, images_repeated=0, unpriced=0, elapsed_ms=6726,
                     input_tokens=2223, micro_usd=12339, navigation_micro_usd=12339)
        data = dict(root.detail, refillDone=True, refillDoneFrom=str(root.pk), worker_version="a"*64,
                    routes=dict(local=1, recovery=1, vision=1), usage={"0": {}, "1": usage},
                    message=REFILL_DISMISSALS["dismissal"])
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="incomplete",
                                 execution="worker", request_key=uuid5(root.request_key, "stp"), detail=data)
        first = ScreenIncident.objects.create(job=job, phase="event_run", attempts=1, decisions=[proposal])
        last = ScreenIncident.objects.create(job=job, phase="menu", decisions=[stop])
        PoolSlot.objects.get(tenant=self.t).save()
        job.save()
        self.grant.job_ids.append(str(job.pk))
        self.grant.save()
        args.update(refill_done_from=str(job.pk), nonce=str(uuid5(job.request_key, "stp")))
        for message in REFILL_DISMISSALS.values():
            job.detail = dict(data, message=message)
            self.assertTrue(jobs._refill_unsent(job))
        for change in (dict(message="回體提示核對期間畫面中斷，沒有重試。"), dict(message="未能核實唯一的回體完成提示。"),
                       dict(routes={"vision": True}), dict(routes={"vision": 1, "agentInputs": 1}),
                       dict(usage={"0": {"calls": 1}, "1": usage}), dict(usage={"1": usage})):
            job.detail = dict(data, **change)
            self.assertFalse(jobs._refill_unsent(job))
        for key in (*usage, "replayed", "jev_calls", "neutral_next_sent"):
            job.detail = dict(data, usage={"0": {}, "1": dict(usage, **{key: usage.get(key, 0)+1})})
            self.assertFalse(jobs._refill_unsent(job), key)
        job.detail = data
        for change in (dict(cost=True), dict(input_tokens=2224), dict(elapsed_ms=6727), dict(frame_ids=[1, 2]),
                       dict(called=False), dict(target_box_supplied=False), dict(outcome="acknowledged"), dict(action="wait")):
            ScreenIncident.objects.filter(pk=first.pk).update(decisions=[dict(proposal, **change)])
            self.assertFalse(jobs._refill_unsent(job))
        ScreenIncident.objects.filter(pk=first.pk).update(phase="menu", attempts=0, decisions=[stop])
        ScreenIncident.objects.filter(pk=last.pk).update(phase="event_run", attempts=1, decisions=[proposal])
        self.assertFalse(jobs._refill_unsent(job))
        first.save()
        ScreenIncident.objects.filter(pk=last.pk).update(phase="menu", attempts=0, decisions=[dict(stop, action="tap", outcome="acknowledged"), stop])
        self.call("start_test_run", **args, error=True)
        last.save()
        task = self.call("start_test_run", **args)
        self.assertEqual(self.call("start_test_run", **args), task)
        self.assertEqual(Job.objects.get(pk=job.pk).detail, data)
        self.wake.assert_called_once()

    def test_refill_stop_is_exact_and_scoped_to_historical_handoffs(self):
        _, retry = self.verified_test_phone()
        source = Job.objects.get(pk=retry["job_id"])
        data = dict(id="grass", count=1, phase="off", workerControl="vmos_session_v1", worker_version="a"*64,
                    refillDone=True, refillDoneFrom=str(source.pk), message="未能核實唯一的回體完成提示。")
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="incomplete",
                                 request_key=uuid5(source.request_key, "stp"), detail=data)
        self.grant.job_ids.extend([str(job.pk), str(uuid4())])
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True, metadata_only=True)
        result = self.call("get_job_log", **args)
        self.assertEqual(result["refill_stop"], "panel")
        self.assertIsNone(result["message"])
        self.assertNotIn("refill_stop", self.call("get_job_log", **dict(args, inspect_frames=False)))
        self.assertEqual(self.call("get_job_log", **dict(args, metadata_only=False))["refill_stop"], "panel")
        for change in (dict(message=data["message"]+"x"), dict(message=None), dict(workerControl=None),
                       dict(refillDone=False), dict(refillDoneFrom=str(uuid4())), dict(phase="paused")):
            Job.objects.filter(pk=job.pk).update(detail=dict(data, **change))
            self.assertNotIn("refill_stop", self.call("get_job_log", **args))
        for reason, code in (("未找到回體完成提示框。", "empty"), ("出現多個回體完成提示框。", "multiple"),
                             ("回體完成提示出現輸入欄。", "rectangles"), ("回體完成提示框位置不符。", "geometry"),
                             ("回體完成提示控制不符。", "controls")):
            Job.objects.filter(pk=job.pk).update(detail=dict(data, message=reason))
            self.assertEqual(self.call("get_job_log", **args)["refill_stop"], code)
        Job.objects.filter(pk=job.pk).update(detail=dict(data, message="未確認完成提示已關閉，沒有重按。"))
        self.assertEqual(self.call("get_job_log", **args)["refill_stop"], "not_closed")
        self.grant.job_ids.remove(str(source.pk))
        self.grant.save()
        self.assertNotIn("refill_stop", self.call("get_job_log", **args))

    def test_revisit_requires_one_explicit_new_round_and_its_own_nonce(self):
        args, retry = self.verified_test_phone()
        start = dict(args, tier_revisit=True)
        tools = {t["name"]: t["inputSchema"] for t in self.rpc().json()["result"]["tools"]}
        self.assertIn("tier_revisit", tools["start_test_run"]["properties"])
        self.assertNotIn("tier_revisit", tools["start_test_run"]["required"])
        self.assertNotIn("tier_revisit", tools["retry_test_run"]["properties"])
        self.assertTrue(self.rpc(name="retry_test_run", **retry, tier_revisit=True).json()["result"]["isError"])
        for value in (1, "true", None):
            self.assertTrue(self.rpc(name="start_test_run", **args, tier_revisit=value).json()["result"]["isError"])
        for change in (dict(rounds=2), dict(video_probe=True), dict(live_video=True), dict(seek_shortage=True)):
            self.call("start_test_run", **dict(start, **change), error=True)
        self.call("start_test_run", stage_id="grass", nonce=args["nonce"], tier_revisit=True, error=True)
        self.wake.assert_not_called()
        summary = self.call("start_test_run", **start)
        self.assertEqual(self.call("start_test_run", **start), summary)
        job = Job.objects.get(pk=summary["job_id"])
        self.assertIs(job.options["tierRevisitCheck"], True)
        self.assertIs(job.detail["tierRevisitCheck"], True)
        self.call("start_test_run", **args, error=True)
        job.active, job.options, job.result = False, {}, "incomplete"
        job.save()
        self.assertEqual(self.call("start_test_run", **start)["job_id"], str(job.pk))
        self.call("start_test_run", **args, tier_revisit=False, error=True)
        self.call("retry_test_run", **dict(retry, job_id=str(job.pk)), error=True)
        self.wake.assert_called_once()

    def test_live_video_binds_one_new_round_and_exposes_only_closed_inspected_stats(self):
        args, retry = self.verified_test_phone()
        start = dict(args, live_video=True)
        self.assertTrue(self.rpc(name="retry_test_run", **retry, live_video=True).json()["result"]["isError"])
        for value in (1, "true", None):
            self.assertTrue(self.rpc(name="start_test_run", **args, live_video=value).json()["result"]["isError"])
        for change in (dict(rounds=2), dict(video_probe=True), dict(seek_shortage=True)):
            self.call("start_test_run", **dict(start, **change), error=True)
        self.call("start_test_run", stage_id="grass", nonce=args["nonce"], live_video=True, error=True)
        self.wake.assert_not_called()
        summary = self.call("start_test_run", **start)
        self.assertEqual(self.call("start_test_run", **start), summary)
        for change in ({}, dict(video_probe=True), dict(seek_shortage=True)):
            self.call("start_test_run", **args, **change, error=True)
        self.wake.assert_called_once()
        key = summary["job_id"]
        inspect = dict(job_id=key, inspect_frames=True)
        job = Job.objects.get(pk=key)
        self.assertIs(job.options["liveVideo"], True)
        self.assertIs(job.detail["liveVideo"], True)
        stats = dict(code=0, fresh=2, late=0, span_ms=190, pts_span_ms=180, gap_ms=190, lag_ms=10, first_ms=50)
        job.detail = detail = dict(job.detail, liveVideoStats=stats)
        job.save()
        self.assertNotIn("live_video_stats", self.call("get_job_log", **inspect))
        job.active, job.options, job.result = False, {}, "success"
        job.save()
        self.assertEqual(self.call("start_test_run", **start)["job_id"], key)
        self.call("start_test_run", **args, error=True)
        self.assertNotIn("live_video_stats", self.call("get_job_log", job_id=key))
        self.assertNotIn("live_video_stats", self.call("get_job_log", **inspect, metadata_only=True))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        self.assertNotIn("live_video_stats", self.rpc("/mcp", read, "get_job_log", **inspect).text)
        result = self.call("get_job_log", **inspect)
        self.assertEqual(result["live_video_stats"], stats)
        self.assertTrue({"liveVideoStats", "grantBinding", "video_stats"}.isdisjoint(result))
        long_run = dict(stats, fresh=1100, span_ms=209000, pts_span_ms=208990)
        job.detail = dict(detail, liveVideoStats=long_run)
        job.save()
        self.assertEqual(self.call("get_job_log", **inspect)["live_video_stats"], long_run)
        for change in (dict(liveVideo=1), dict(count=2), dict(videoProbe=True), dict(seekShortage=True),
                       dict(retryOf=str(uuid4())), dict(liveVideoStats=dict(stats, fresh=1)),
                       dict(liveVideoStats=dict(stats, pts_span_ms=0)),
                       dict(liveVideoStats=dict(stats, fresh=True)), dict(liveVideoStats=dict(stats, extra="PRIVATE"))):
            with self.subTest(change=change):
                job.detail = dict(detail, **change)
                job.save()
                self.assertNotIn("live_video_stats", self.call("get_job_log", **inspect))

    def test_live_video_stop_only_maps_exact_messages_for_inspected_incomplete_runs(self):
        args, _ = self.verified_test_phone()
        key = self.call("start_test_run", **args, live_video=True)["job_id"]
        job = Job.objects.get(pk=key)
        inspect = dict(job_id=key, inspect_frames=True)
        stats = dict(code=0, fresh=2, late=0, span_ms=190, pts_span_ms=180, gap_ms=190, lag_ms=10, first_ms=50)
        detail = dict(job.detail, liveVideoStats=stats, message="選單已變更，沒有操作。")
        job.detail, job.result = detail, "incomplete"
        job.save()
        self.assertNotIn("live_video_stop", self.call("get_job_log", **inspect))
        job.active, job.options = False, {}
        for message, expected in ((detail["message"], "menu_changed"), ("選單畫面已過期，沒有操作。", "menu_expired"),
                                  ("串流已中斷，未再次操作。", "stream_interrupted"), ("選單提案已過期，沒有操作。", "proposal_expired")):
            job.detail = dict(detail, message=message)
            job.save()
            self.assertEqual(self.call("get_job_log", **inspect)["live_video_stop"], expected)
        self.assertNotIn("live_video_stop", self.call("get_job_log", job_id=key))
        self.assertNotIn("live_video_stop", self.call("get_job_log", **inspect, metadata_only=True))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        self.assertNotIn("live_video_stop", self.rpc("/mcp", read, "get_job_log", **inspect).text)
        for outcome, change in (("success", {}), ("incomplete", dict(count=2)), ("incomplete", dict(liveVideo=False)),
                                ("incomplete", dict(message=detail["message"] + " PRIVATE")), ("incomplete", dict(message="PRIVATE"))):
            job.result, job.detail = outcome, detail | change
            job.save()
            result = self.call("get_job_log", **inspect)
            self.assertNotIn("live_video_stop", result)
            self.assertNotIn("PRIVATE", str(result))

    def test_seek_shortage_binds_the_nonce_and_only_marks_closed_granted_runs(self):
        args, retry = self.verified_test_phone()
        for value in (1, "true", 0, None):
            self.assertTrue(self.rpc(name="start_test_run", **args, seek_shortage=value).json()["result"]["isError"])
        self.assertTrue(self.rpc(name="retry_test_run", **retry, seek_shortage=True).json()["result"]["isError"])
        self.call("start_test_run", stage_id="grass", nonce=args["nonce"], seek_shortage=True, error=True)
        self.call("start_test_run", **dict(args, rounds=2), seek_shortage=True, error=True)
        self.call("start_test_run", **args, seek_shortage=True, video_probe=True, error=True)
        old = dict(args, nonce=str(self.t.jobs.get().request_key))
        self.assertEqual(self.call("start_test_run", **old), self.call("start_test_run", **old, seek_shortage=False))
        self.call("start_test_run", **old, seek_shortage=True, error=True)
        self.wake.assert_not_called()
        summary = self.call("start_test_run", **args, seek_shortage=True)
        self.assertEqual(self.call("start_test_run", **args, seek_shortage=True), summary)
        self.call("start_test_run", **args, error=True)
        self.call("start_test_run", **args, video_probe=True, error=True)
        self.wake.assert_called_once()
        key = summary["job_id"]
        self.assertNotIn("seek_shortage", self.call("get_job_log", job_id=key))
        job = Job.objects.get(pk=key)
        self.assertIs(job.options["seekShortage"], True)
        self.assertIs(job.detail["seekShortage"], True)
        job.active, job.options, job.result = False, {}, "incomplete"
        job.save()
        self.assertEqual(self.call("start_test_run", **args, seek_shortage=True)["job_id"], key)
        self.call("start_test_run", **args, seek_shortage=False, error=True)
        self.assertIs(self.call("get_job_log", job_id=key)["seek_shortage"], True)
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        self.assertNotIn("seek_shortage", self.rpc("/mcp", read, "get_job_log", job_id=key).text)
        detail = job.detail
        for change in (dict(seekShortage=1), dict(videoProbe=True), dict(count=2), dict(retryOf=str(uuid4()))):
            job.detail = dict(detail, **change)
            job.save()
            self.assertNotIn("seek_shortage", self.call("get_job_log", job_id=key))

    def test_video_probe_requires_a_new_explicit_single_round_and_binds_the_nonce(self):
        args, retry = self.verified_test_phone()
        for invalid in (1, "true", 0, None):
            response = self.rpc(name="start_test_run", **args, video_probe=invalid)
            self.assertTrue(response.json()["result"]["isError"])
        self.assertTrue(self.rpc(name="retry_test_run", **retry, video_probe=True).json()["result"]["isError"])
        self.call("start_test_run", stage_id="grass", nonce=args["nonce"], video_probe=True, error=True)
        self.call("start_test_run", **dict(args, rounds=2), video_probe=True, error=True)
        old = dict(args, nonce=str(self.t.jobs.get().request_key))
        self.assertEqual(self.call("start_test_run", **old), self.call("start_test_run", **old, video_probe=False))
        self.call("start_test_run", **old, video_probe=True, error=True)
        self.grant.pool_grant = "changed"
        self.grant.save()
        self.call("start_test_run", **args, video_probe=True, error=True)
        self.grant.pool_grant = self.t.pool["grant"]
        self.grant.save()
        self.wake.assert_not_called()
        summary = self.call("start_test_run", **args, video_probe=True)
        self.assertEqual(self.call("start_test_run", **args, video_probe=True), summary)
        self.call("start_test_run", **args, seek_shortage=True, error=True)
        self.call("start_test_run", **args, error=True)
        self.call("start_test_run", **args, video_probe=False, error=True)
        self.wake.assert_called_once()
        job = Job.objects.get(pk=summary["job_id"])
        self.assertIs(job.detail["videoProbe"], True)
        self.assertIs(job.options["videoProbe"], True)
        job.options.update(videoProbe=False)
        job.save()
        self.call("start_test_run", **args, video_probe=True, error=True)

    def test_navigation_retry_pins_original_slot_and_binds_nonce(self):
        slot, args = self.paused_navigation()
        summary = self.call("retry_test_run", **args)
        self.assertEqual(self.call("retry_test_run", **args), summary)
        self.call("start_test_run", error=True, nonce=args["nonce"], stage_id="grass", rounds=1)
        self.call("retry_test_run", error=True, **dict(args, nonce=str(uuid4())))
        self.wake.assert_called_once()
        self.t.refresh_from_db()
        self.assertFalse(self.t.pool["paused"])
        retry = self.t.jobs.get(active=True)
        self.assertEqual(str(retry.pk), summary["job_id"])
        self.assertEqual(retry.options["sameSlot"], str(slot.pk))
        self.assertEqual(retry.detail["retryOf"], args["job_id"])
        self.assertEqual((retry.detail["id"], retry.detail["count"]), ("grass", 1))

    def test_navigation_retry_rejects_battle_or_manual_pause(self):
        _, args = self.paused_navigation()
        source = self.t.jobs.get()
        source.detail["usage"]["1"]["battle_ms"] = 100
        source.save()
        self.call("retry_test_run", error=True, **args)
        source.detail["usage"]["1"]["battle_ms"] = 0
        source.save()
        Audit.objects.create(tenant=self.t, who=self.owner.username, event="暫停自動管理")
        self.call("retry_test_run", error=True, **args)
        self.t.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertEqual(self.t.jobs.count(), 1)
        self.wake.assert_not_called()

    def test_navigation_retry_rolls_back_resume_on_invalid_choice(self):
        _, args = self.paused_navigation()
        revision = self.t.revision
        with patch.object(jobs, "validate_choice", side_effect=jobs.Problem("關卡已截止。")) as validate:
            self.call("retry_test_run", error=True, **args)
        validate.assert_called_once()
        self.t.refresh_from_db()
        self.grant.refresh_from_db()
        self.assertTrue(self.t.pool["paused"])
        self.assertEqual(self.t.revision, revision)
        self.assertFalse(Audit.objects.filter(tenant=self.t, event="恢復自動管理").exists())
        self.assertEqual(self.grant.job_ids, [args["job_id"]])
        self.assertEqual(self.t.jobs.count(), 1)
        self.wake.assert_not_called()

    def test_transfer_retry_requires_sync_and_a_distinct_nonce_bound_to_the_run(self):
        source = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="error")
        nonce = uuid4()
        args = dict(job_id=str(source.pk), nonce=str(nonce))
        self.grant.job_ids = [str(source.pk)]
        self.grant.save()
        with patch.object(jobs, "start_test_operation") as start:
            self.call("retry_test_transfer", error=True, **args)
            start.assert_not_called()
            self.grant.sync_role = True
            ordinary = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", active=False)
            self.grant.job_ids.insert(0, str(ordinary.pk))
            self.grant.save()
            self.call("retry_test_transfer", error=True, job_id=args["job_id"], nonce=str(ordinary.request_key))
            check = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", request_key=nonce,
                                       detail=dict(recheckTransfer=args["job_id"]))
            start.return_value = check
            result = self.call("retry_test_transfer", **args)
            self.assertEqual(result["job_id"], str(check.pk))
            self.assertEqual(self.call("retry_test_transfer", **args), result)
            self.call("sync_test_role", error=True, nonce=args["nonce"])
            self.call("retry_test_transfer", error=True, job_id=str(uuid4()), nonce=args["nonce"])
            start.assert_called_once_with(self.grant, "sync", check.request_key, source.pk)

    def test_event_transfer_and_home_recheck_both_permissions_even_on_nonce_reuse(self):
        from .pool_api import new_pool

        self.t.provider = "vmos"
        self.t.handover = dict(pool=dict(new_pool(self.owner), saved=True, bound=True, paused=True))
        self.t.save()
        failed, scan = [Job.objects.create(tenant=self.t, actor=self.owner, action="events", active=False,
                                           result=result, detail=dict(phase="paused", done=0))
                        for result in ("error", "incomplete")]
        origin = str(scan.pk)
        self.grant.pool_grant = self.t.pool["grant"]
        self.grant.job_ids = [str(failed.pk), origin]
        self.grant.sync_role = self.grant.scan_events = True
        self.grant.save()
        for tool, field in (("retry_test_transfer", "transfer_ack"), ("verify_test_home", "home_only"),
                            ("resume_test_login", "resume_login")):
            home = tool != "retry_test_transfer"
            nonce = uuid4()
            args = dict(job_id=origin, nonce=str(nonce))
            with self.subTest(tool=tool), patch.object(jobs, "start_test_operation") as start:
                self.call(tool, error=True, job_id=str(failed.pk), nonce=str(nonce))
                self.call(tool, error=True, job_id=str(uuid4()), nonce=str(nonce))
                for permission in ("scan_events", "sync_role"):
                    setattr(self.grant, permission, False)
                    self.grant.save()
                    self.call(tool, error=True, **args)
                    setattr(self.grant, permission, True)
                self.grant.save()
                start.assert_not_called()
                marker = dict(recheckTransfer=origin)
                options = {}
                if home:
                    marker["recheckHome"] = True
                    options["home_only"] = True
                if tool == "resume_test_login":
                    marker.update(resumeLogin=True, login_probe="home")
                    options["resume_login"] = True
                check = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", request_key=nonce,
                                           active=False, result="success" if home else "incomplete", detail=marker)
                start.return_value = check
                result = self.call(tool, **args)
                self.assertEqual(result["job_id"], str(check.pk))
                self.assertEqual(self.call(tool, **args), result)
                start.assert_called_once_with(self.grant, "sync", nonce, scan.pk, **options)
                log = dict(job_id=str(check.pk), inspect_frames=True)
                report = self.call("get_job_log", **log)
                self.assertIn(field, report)
                if home:
                    other = "verify_test_home" if tool == "resume_test_login" else "resume_test_login"
                    self.call(other, error=True, **args)
                    self.assertIs(result[field], True)
                    self.assertNotIn("transfer_ack", report)
                    alternate = "home_only" if field == "resume_login" else "resume_login"
                    self.assertNotIn(alternate, report)
                    self.assertNotIn(alternate, result)
                if tool == "resume_test_login":
                    self.assertEqual(report["login_probe"], "home")
                    self.call("retry_test_transfer", error=True, **args)
                    self.call("sync_test_role", error=True, nonce=args["nonce"])
                    checks = dict(at_single=True, at_body=False, tap_crop=False, crop_login=True, crop_match=True,
                                  crop_risk=False, at_template=False, at_flat=False)
                    check.detail.update(login_probe="at_mark", login_checks=checks)
                    check.save()
                    report = self.call("get_job_log", **log)
                    self.assertEqual(report["login_probe"], "at_mark")
                    self.assertEqual(report["login_checks"], checks)
                    for invalid in ({}, [], dict(at_single=1), dict(header="private"), dict(checks, private=True),
                                    dict(checks, crop_login="private"), dict(checks, at_flat=0)):
                        check.detail["login_checks"] = invalid
                        check.save()
                        self.assertNotIn("login_checks", self.call("get_job_log", **log))
                    check.detail["login_checks"] = checks
                    for bad in ("private", ["home"]):
                        check.detail["login_probe"] = bad
                        check.save()
                        self.assertTrue({"login_probe", "login_checks"}.isdisjoint(self.call("get_job_log", **log)))
                self.grant.refresh_from_db()
                self.grant.scan_events = False
                self.grant.save()
                self.call(tool, error=True, **args)
                self.assertNotIn(field, self.call("get_job_log", **log))
                self.grant.scan_events = True
                self.grant.save()
                start.assert_called_once()

    def test_resume_login_binds_private_calendar_evidence_to_nonce(self):
        from .pool_api import new_pool

        self.t.provider = "vmos"
        self.t.handover = dict(pool=dict(new_pool(self.owner), saved=True, bound=True, paused=True))
        self.t.save()
        source = Job.objects.create(tenant=self.t, actor=self.owner, action="events", active=False, result="incomplete")
        origin, nonce = str(source.pk), uuid4()
        self.grant.pool_grant = self.t.pool["grant"]
        self.grant.job_ids = [origin]
        self.grant.sync_role = self.grant.scan_events = True
        self.grant.save()
        tool, proof, at = "resume_test_login", "ab"*32, int((timezone.now() - timedelta(days=1)).timestamp())
        schema = next(item["inputSchema"] for item in self.rpc().json()["result"]["tools"] if item["name"] == tool)
        self.assertEqual(set(schema["properties"]), {"job_id", "nonce", "calendar_proof", "observed_at"})
        self.assertEqual(set(schema["required"]), {"job_id", "nonce"})
        args = dict(job_id=origin, nonce=str(nonce))
        evidence = dict(calendar_proof=proof, observed_at=at)
        with patch.object(jobs, "start_test_operation") as start:
            for bad in (dict(calendar_proof=proof), dict(observed_at=at),
                        *(dict(evidence, calendar_proof=p) for p in (None, True, proof.upper(), proof[:-1], proof+"0", "g"*64)),
                        *(dict(evidence, observed_at=v) for v in (None, True, 0, -1, 2**63, str(at)))):
                reply = self.rpc(name=tool, **args, **bad)
                self.assertTrue(reply.json()["result"]["isError"])
                self.assertNotIn(proof, reply.text)
            start.assert_not_called()
            checks = dict(calendar_match=False, at_name=True, at_icon=False, role_match=True,
                          at_fixed=False, at_complete=True, at_contact=False, tap_seen=True, tap_pair=False)
            marker = dict(recheckTransfer=origin, recheckHome=True, resumeLogin=True, login_probe="calendar_mismatch",
                          login_checks=checks, calendarReceipt=dict(proof=proof, at=at))
            check = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", request_key=nonce,
                                       active=False, result="incomplete", detail=marker)
            start.return_value = check
            result = self.call(tool, **args, **evidence)
            self.assertEqual(self.call(tool, **args, **evidence), result)
            for changed in ({}, dict(evidence, observed_at=at+1), dict(evidence, calendar_proof="cd"*32)):
                self.call(tool, error=True, **args, **changed)
            self.call("verify_test_home", error=True, **args)
            self.call("retry_test_transfer", error=True, **args)
            start.assert_called_once_with(self.grant, "sync", nonce, source.pk, home_only=True, resume_login=True, **evidence)
        log = self.call("get_job_log", job_id=str(check.pk))
        self.assertIs(log["calendar_checked"], True)
        self.assertEqual(log["login_checks"], checks)
        for value in (proof, str(at), "calendarReceipt", "calendar_proof", "observed_at"):
            self.assertNotIn(value, str((result, log)))
        self.assertFalse(Audit.objects.filter(note__contains=proof).exists())

    def test_home_verification_is_bound_to_the_granted_run_and_its_own_nonce(self):
        from fastapi import HTTPException
        from .mcp_server import _start
        from .pool_api import new_pool

        self.t.provider = "vmos"
        self.t.handover = dict(pool=dict(new_pool(self.owner), saved=True, bound=True, paused=True))
        self.t.save()
        source, other = [Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                            result="incomplete") for _ in range(2)]
        origin, nonce = str(source.pk), uuid4()
        transfer = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", active=False, result="incomplete",
                                      detail=dict(recheckTransfer=origin))
        self.grant.job_ids = [origin, str(transfer.pk)]
        self.grant.save()
        args = dict(job_id=origin, nonce=str(nonce))
        with patch.object(jobs, "start_test_operation") as start:
            self.call("verify_test_home", error=True, **args)
            self.grant.sync_role = True
            self.grant.save()
            self.call("verify_test_home", error=True, **args)
            self.grant.pool_grant = self.t.pool["grant"]
            self.grant.save()
            for job_id in (other.pk, transfer.pk):
                self.call("verify_test_home", error=True, job_id=str(job_id), nonce=str(nonce))
            self.call("verify_test_home", error=True, job_id=origin, nonce=str(transfer.request_key))
            for action, previous, extra in (("run", source.pk, {}), ("sync", None, {}),
                                            ("sync", source.pk, dict(checked_job=transfer.pk, observed_at=1))):
                with self.assertRaises(HTTPException):
                    _start(self.grant, "grass", nonce, action, previous, home_only=True, **extra)
            start.assert_not_called()
            marker = dict(recheckTransfer=origin, recheckHome=True)
            home = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", request_key=nonce, detail=marker,
                                      options=dict(marker, vmosDownload=False, vmosTransfer=False, rentVmos=False))
            start.return_value = home
            result = self.call("verify_test_home", **args)
            self.assertEqual(result["job_id"], str(home.pk))
            self.assertIs(result["home_only"], True)
            self.assertEqual(self.call("verify_test_home", **args), result)
            self.call("retry_test_transfer", error=True, **args)
            self.call("sync_test_role", error=True, nonce=args["nonce"])
            home.options["vmosDownload"] = True
            home.save()
            self.call("verify_test_home", error=True, **args)
            self.assertNotIn("home_only", self.call("get_job_log", job_id=str(home.pk)))
            home.active, home.result, home.options = False, "success", {}
            home.save()
            self.assertEqual(self.call("verify_test_home", **args)["job_id"], str(home.pk))
            self.grant.refresh_from_db()
            self.grant.pool_grant = "changed"
            self.grant.save()
            self.call("verify_test_home", error=True, **args)
            self.grant.pool_grant = self.t.pool["grant"]
            self.grant.save()
            start.assert_called_once_with(self.grant, "sync", nonce, source.pk, home_only=True)
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.job_ids, [origin, str(transfer.pk), str(home.pk)])
        with patch("portal.pool.transfer_not_attempted") as probe:
            for inspect in (False, True):
                log = self.call("get_job_log", job_id=str(home.pk), inspect_frames=inspect)
                self.assertIs(log["home_only"], True)
                self.assertNotIn("transfer_ack", log)
                self.assertNotIn("transfer_check_reason", log)
                self.assertNotIn(origin, str(log))
            probe.assert_not_called()
        for change in (dict(recheckHome=False), dict(recheckHome=1), dict(operatorReceipt=None),
                       dict(resumeLogin=False), dict(resumeLogin=1)):
            home.detail = dict(recheckTransfer=origin, recheckHome=True) | change
            home.save()
            self.call("verify_test_home", error=True, **args)
            self.call("resume_test_login", error=True, **args)
            self.call("retry_test_transfer", error=True, **args)
            self.assertNotIn("home_only", self.call("get_job_log", job_id=str(home.pk)))
            self.assertNotIn("resume_login", self.call("get_job_log", job_id=str(home.pk)))

    def test_results_return_is_scoped_deduplicated_and_disjoint_from_sync(self):
        from .mcp_server import tools

        _, retry = self.verified_test_phone()
        source = Job.objects.get(pk=retry["job_id"])
        origin = str(source.pk)
        nonce = uuid5(source.pk, "return-results")
        tool = "return_test_results"
        with TestClient(tools(test=True)) as web:
            self.assertEqual(web.post(f"/results/{origin}/return?nonce={nonce}").status_code, 400)
            self.assertEqual(web.post(f"/sync/{nonce}?result_from={origin}").status_code, 400)
        for extra in (dict(nonce=str(nonce)), dict(rounds=1), dict(home_only=True), dict(stage_id="grass")):
            self.assertTrue(self.rpc(name=tool, job_id=origin, **extra).json()["result"]["isError"])
        with patch.object(jobs, "start_test_operation") as start:
            self.call(tool, job_id=origin, error=True)
            self.grant.sync_role = True
            self.grant.save()
            self.call(tool, job_id=str(uuid4()), error=True)
            self.grant.budget_micro_usd = 1
            self.grant.save()
            source.detail["usage"] = {"1": {"micro_usd": 1}}
            source.save()
            self.call(tool, job_id=origin, error=True)
            start.assert_not_called()
            self.grant.budget_micro_usd = None
            self.grant.save()
            detail = dict(resultFrom=origin, returnState="returned", phase="off")
            check = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", request_key=nonce,
                                       active=False, result="success", detail=detail)
            start.return_value = check
            expected = dict(job_id=str(check.pk), action="sync", active=False, result="success", **detail)
            self.assertEqual(self.call(tool, job_id=origin), expected)
            self.assertEqual(self.call(tool, job_id=origin), expected)
            self.call("sync_test_role", nonce=str(nonce), error=True)
            self.call("retry_test_transfer", job_id=origin, nonce=str(nonce), error=True)
            log = self.call("get_job_log", job_id=str(check.pk))
            self.assertEqual((log["resultFrom"], log["returnState"]), (origin, "returned"))
            check.detail["returnState"] = "private"
            check.save()
            self.assertNotIn("returnState", self.call(tool, job_id=origin))
            check.detail = {}
            check.save()
            self.call(tool, job_id=origin, error=True)
            start.assert_called_once_with(self.grant, "sync", nonce, result_from=source.pk)

    def test_results_return_child_is_bound_to_the_granted_parent(self):
        _, retry = self.verified_test_phone()
        origin = retry["job_id"]
        source = Job.objects.get(pk=origin)
        tool = "return_test_results"
        self.grant.sync_role = True
        self.grant.save()
        parent = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", active=False, result="incomplete",
                                    detail=dict(resultFrom=origin, phase="off", returnState="unsafe"),
                                    request_key=uuid5(source.pk, "return-results"))
        after = str(parent.pk)
        nonce = uuid5(parent.pk, "return-results")
        child = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", active=False, result="incomplete",
                                   detail=dict(resultFrom=origin, returnAfter=after, phase="off", returnState="locked_target"),
                                   request_key=nonce)
        with patch.object(jobs, "start_test_operation", return_value=child) as start:
            self.call(tool, job_id=after, error=True)
            self.grant.job_ids.append(after)
            self.grant.save()
            self.call(tool, job_id=after, error=True)
            start.assert_not_called()
            first = dict(resultFrom=origin, returnClaim="unclaimed")
            second = dict(first, returnAfter=after)
            with (patch.object(jobs, "return_receipt", side_effect=lambda j: first if j.pk == parent.pk else second),
                  patch.object(jobs, "result_history", return_value=True) as history):
                self.assertEqual(self.call("get_job_log", job_id=after)["returnClaim"], "unclaimed")
                result = self.call(tool, job_id=after)
                self.assertEqual(result, dict(second, job_id=str(child.pk), action="sync", active=False,
                                              phase="off", result="incomplete", returnState="locked_target"))
                self.assertEqual(self.call(tool, job_id=after), result)
                self.assertEqual(self.call(tool, job_id=origin)["job_id"], after)
                self.call("sync_test_role", nonce=str(nonce), error=True)
                history.return_value = False
                self.assertNotIn("resultFrom", self.call("get_job_log", job_id=str(child.pk)))
                self.call(tool, job_id=after, error=True)
                start.assert_called_once_with(self.grant, "sync", nonce, result_from=source.pk, return_after=parent.pk)

    def test_transfer_panel_proof_is_private_and_bound_to_the_check_and_nonce(self):
        tool, proof, nonce = "retry_test_transfer", "ab"*32, uuid4()
        schema = next(item["inputSchema"] for item in self.rpc().json()["result"]["tools"] if item["name"] == tool)
        self.assertEqual(set(schema["properties"]), {"job_id", "nonce", "checked_job", "observed_at", "panel_proof"})
        self.assertEqual(set(schema["required"]), {"job_id", "nonce"})
        source = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="error",
                                    detail=dict(id="grass"))
        origin = str(source.pk)
        checked = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", active=False, result="incomplete",
                                     detail=dict(recheckTransfer=origin))
        self.grant.sync_role = True
        self.grant.job_ids = [origin, str(checked.pk)]
        self.grant.save()
        at = int(timezone.now().timestamp())
        args = dict(job_id=origin, nonce=str(nonce))
        evidence = dict(checked_job=str(checked.pk), observed_at=at)
        with patch.object(jobs, "start_test_operation") as start:
            for invalid in (dict(args, panel_proof=proof), *(dict(args, **evidence, panel_proof=p)
                            for p in (None, True, proof.upper(), proof[:-1], proof+"0", "z"*64))):
                response = self.rpc(name=tool, **invalid)
                self.assertTrue(response.json()["result"]["isError"])
                if isinstance(invalid["panel_proof"], str):
                    self.assertNotIn(invalid["panel_proof"], response.text)
            start.assert_not_called()
            receipt = dict(job=str(checked.pk), at=at, proof=proof)
            check = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", request_key=nonce,
                                       active=False, result="success", detail=dict(recheckTransfer=origin, operatorReceipt=receipt))
            start.return_value = check
            result = self.call(tool, **args, **evidence, panel_proof=proof)
            self.assertEqual(self.call(tool, **args, **evidence, panel_proof=proof), result)
            self.call(tool, error=True, **args, **evidence)
            self.call(tool, error=True, **args, **evidence, panel_proof="cd"*32)
            start.assert_called_once_with(self.grant, "sync", nonce, source.pk, checked_job=checked.pk,
                                          observed_at=at, proof=proof)
        inspected = self.call("get_job_log", job_id=str(check.pk), inspect_frames=True)
        self.assertIs(inspected["operator_checked"], True)
        self.assertNotIn(proof, str((result, inspected)))
        self.assertFalse(Audit.objects.filter(note__contains=proof).exists())

    def test_transfer_operator_check_is_paired_and_bound_to_the_same_nonce(self):
        from fastapi import HTTPException
        from .mcp_server import _start

        source = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="error",
                                    detail=dict(id="grass"))
        origin = str(source.pk)
        checked = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", active=False, result="incomplete",
                                     detail=dict(recheckTransfer=origin))
        self.grant.sync_role = True
        self.grant.job_ids = [origin, str(checked.pk)]
        self.grant.save()
        nonce, at = uuid4(), int((timezone.now() - timedelta(days=1)).timestamp())
        args = dict(job_id=origin, nonce=str(nonce))
        evidence = dict(checked_job=str(checked.pk), observed_at=at)
        with patch.object(jobs, "start_test_operation") as start:
            for value in (True, 0, -1, 2**63, str(at)):
                with self.subTest(observed_at=value):
                    reply = self.rpc(name="retry_test_transfer", **args, **dict(evidence, observed_at=value))
                    self.assertTrue(reply.json()["result"]["isError"])
            for action, previous in (("sync", None), ("run", source.pk)):
                with self.assertRaises(HTTPException) as failure:
                    _start(self.grant, "grass", nonce, action, previous, 1, checked_job=checked.pk, observed_at=at)
                self.assertEqual(failure.exception.status_code, 409)
            for key, value in evidence.items():
                self.call("retry_test_transfer", error=True, **args, **{key: value})
            self.call("retry_test_transfer", error=True, **dict(args, nonce=str(checked.request_key)), **evidence)
            start.assert_not_called()
            receipt = dict(job=str(checked.pk), at=at)
            check = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", request_key=nonce,
                                       active=False, result="success", detail=dict(recheckTransfer=origin, operatorReceipt=receipt))
            start.return_value = check
            result = self.call("retry_test_transfer", **args, **evidence)
            self.assertEqual(result["job_id"], str(check.pk))
            self.assertEqual(self.call("retry_test_transfer", **args, **evidence), result)
            for changed in ({}, dict(evidence, checked_job=str(uuid4())), dict(evidence, observed_at=at+1)):
                self.call("retry_test_transfer", error=True, **args, **changed)
            self.call("retry_test_transfer", error=True, **dict(args, job_id=str(uuid4())), **evidence)
            start.assert_called_once_with(self.grant, "sync", nonce, source.pk, checked_job=checked.pk, observed_at=at)
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.job_ids, [origin, str(checked.pk), str(check.pk)])
        with patch("portal.pool.transfer_not_attempted", return_value=False):
            plain = self.call("get_job_log", job_id=str(check.pk))
            inspected = self.call("get_job_log", job_id=str(check.pk), inspect_frames=True)
            self.assertNotIn("operator_checked", plain)
            self.assertIs(inspected["operator_checked"], True)
            for data in (result, plain, inspected):
                self.assertNotIn("operatorReceipt", str(data))
                self.assertNotIn(str(checked.pk), str(data))
                self.assertNotIn(str(at), str(data))
            self.grant.job_ids.remove(str(checked.pk))
            self.grant.save()
            self.assertNotIn("operator_checked", self.call("get_job_log", job_id=str(check.pk), inspect_frames=True))

    def test_transfer_check_only_reports_fixed_reasons_for_inspected_closed_rechecks(self):
        from scripts import dorapo_harness
        from .transfer_screen import TRANSFER_CHECKS, TRANSFER_PROBES
        from .vmos_panels import LOGIN_CHECKS, LOGIN_PROBES

        self.assertEqual(dorapo_harness.LOGIN_CHECKS, LOGIN_CHECKS)
        self.assertEqual(dorapo_harness.LOGIN_PROBES, LOGIN_PROBES)
        self.assertEqual(dorapo_harness.TRANSFER_CHECKS, TRANSFER_CHECKS | {"pair", "fresh"})
        self.assertEqual(dorapo_harness.TRANSFER_PROBES, TRANSFER_PROBES)
        checks = [dict(panel=True, red=False, tail_rim=False, tail_blank=False),
                  dict(fresh=False, panel_match=True, tail_clear=True, tail_digit_outside=False)]
        source = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False)
        sync = Job.objects.create(tenant=self.t, actor=self.owner, action="sync", active=False, result="incomplete",
                                  detail=dict(message="未能核對遊戲引繼，沒有重送。 已暫停管理。", transfer_probe="row_conflict",
                                              transfer_checks=checks))
        self.grant.sync_role = True
        self.grant.job_ids = [str(source.pk), str(sync.pk)]
        self.grant.save()
        args = dict(job_id=str(sync.pk), inspect_frames=True)
        with patch("portal.pool.transfer_not_attempted", return_value=True) as check:
            normal = self.call("get_job_log", **args)
            self.assertNotIn("transfer_check_reason", normal)
            self.assertNotIn("transfer_probe", normal)
            self.assertNotIn("transfer_checks", normal)
            sync.detail["recheckTransfer"] = str(source.pk)
            sync.active = True
            sync.save()
            self.assertNotIn("transfer_ack", self.call("get_job_log", **args))
            sync.active = False
            sync.save()
            plain = self.call("get_job_log", job_id=str(sync.pk))
            self.assertNotIn("transfer_ack", plain)
            self.assertNotIn("transfer_probe", plain)
            self.assertNotIn("transfer_checks", plain)
            check.assert_not_called()
            row = self.call("get_job_log", **args)
            self.assertEqual((row["transfer_check_reason"], row["transfer_ack"]), ("blocked", "not_attempted"))
            self.assertEqual(row["transfer_probe"], "row_conflict")
            self.assertEqual(row["transfer_checks"], checks)
            sync.detail["transfer_probe"] = "row_external"
            sync.save()
            self.assertEqual(self.call("get_job_log", **args)["transfer_probe"], "row_external")
            sync.result = "success"
            sync.save()
            success = self.call("get_job_log", **args)
            self.assertNotIn("transfer_probe", success)
            self.assertNotIn("transfer_checks", success)
            check.return_value = False
            sync.result = "incomplete"
            for invalid in ([checks[0], dict(text="private")], [dict(red=1)], checks * 2, [dict(private=True)]):
                sync.detail["transfer_checks"] = invalid
                sync.save()
                self.assertNotIn("transfer_checks", self.call("get_job_log", **args))
            sync.detail["transfer_probe"] = "private"
            sync.detail["message"] += "private"
            sync.save()
            row = self.call("get_job_log", **args)
            self.assertEqual((row["transfer_check_reason"], row["transfer_ack"]), ("unknown", "unknown"))
            self.assertNotIn("transfer_probe", row)
            self.assertNotIn("private", str(row))

    def test_explicit_operation_scope(self):
        nonce = str(uuid4())
        self.t.provider, self.t.device, self.t.label, self.t.signature = "vmos", "v08", "phone", b"role"
        self.t.save()
        self.call("retry_test_scan", error=True, job_id=str(uuid4()), nonce=nonce)
        self.call("scan_test_events", error=True, nonce=nonce)
        self.grant.scan_events = self.grant.all_stages = True
        self.grant.stage_ids = []
        self.grant.expires = None
        self.grant.save()
        self.assertTrue(self.call("get_test_scope")["stages"])
        self.call("sync_test_role", error=True, nonce=nonce)
        with patch("portal.dispatch.check_heartbeat"), patch("portal.dispatch.wake"), patch(
                "portal.jobs.lease_current", return_value=True):
            result = self.call("scan_test_events", nonce=nonce)
            self.assertEqual(result, self.call("scan_test_events", nonce=nonce))
            self.call("start_test_run", error=True, nonce=nonce, stage_id="grass")
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.used_rounds, 0)
        self.assertEqual(self.grant.job_ids, [result["job_id"]])
        job = Job.objects.get(pk=result["job_id"])
        job.detail.update(scanPartial=True, scanStage="difficulty", message="已同步角色首頁。已記錄 9 個活動、48 個難度，其中 48 個可選。活動掃描已達工作時限。")
        job.save()
        recent, = self.call("get_test_diagnostics")["recent"]
        self.assertTrue(recent["scanPartial"])
        self.assertTrue(recent["scanTimeout"])
        self.assertEqual(recent["scanStage"], "difficulty")

    def test_trial_observations_stay_within_the_test_catalogue_and_keep_their_positions(self):
        from drapo import jev, vision_agent
        from drapo.quests import Quest
        from .cloud_vision import event_key
        from .vmos_scan import scan_family

        name = "試験"
        family = scan_family(name)
        key = event_key(dict(jp=name, level="初級"), vmos=True)
        target = Quest(key, name, name, 0, difficulty="初級", vmos_event=True)
        start = dict(game_version="4150", hints=True, jev=jev.MODEL, vision=vision_agent.MODEL,
                     loaded="a"*64, available="b"*64, scan_cache="c"*64, seen=["d"*64, family], listed=["d"*64])
        row = dict(family=family, stage=key, source="model", access="open")
        evidence = dict(complete=True, home=True, error=False, rows=[
            dict(row, family="d"*64), dict(row, stage=None), row])
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="events", active=False, result="success",
                                 options={}, detail=dict(worker_version="a"*64, memory_start=start, scanPartial=False,
                                                         scan_observations=evidence))
        self.grant.job_ids = [str(job.pk)]
        self.grant.scan_events = self.grant.all_stages = True
        self.grant.save()
        opts = dict(job_id=str(job.pk), metadata_only=True)
        with patch("portal.mcp_server.catalogue_for", return_value={key: target}):
            self.assertNotIn("memory_start", self.call("get_job_log", job_id=str(job.pk)))
            result = self.call("get_job_log", **opts)
            self.assertEqual(result["memory_start"]["seen"], [family])
            self.assertEqual(result["memory_start"]["listed"], [])
            report = result["scan_observations"]
            self.assertEqual([r["ordinal"] for r in report["rows"]], [2, 3])
            self.assertTrue(report["filtered"])
            self.assertFalse(report["complete"])
            evidence["rows"].pop(0)
            job.save()
            result = self.call("get_job_log", **opts)
            self.assertTrue(result["scan_observations"]["complete"])
            job.result = "incomplete"
            job.save()
            self.assertFalse(self.call("get_job_log", **opts)["scan_observations"]["complete"])
            self.grant.all_stages = False
            self.grant.save()
            self.assertNotIn("memory_start", self.call("get_job_log", **opts))

    def test_worker_control_requires_an_explicit_closed_versioned_single_test_run(self):
        legacy = dict(id="grass", count=1, worker_version="b"*64)
        detail = dict(legacy, workerControl="vmos_session_v1")
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                 result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.scan_events = self.grant.all_stages = True
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True, metadata_only=True)
        log = self.call("get_job_log", **args)
        self.assertEqual(log["worker_control"], "vmos_session_v1")
        self.assertNotIn("assisted", log)
        for flag in ("inspect_frames", "metadata_only"):
            self.assertNotIn("worker_control", self.call("get_job_log", **(args | {flag: False})))
        read = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        plain = self.rpc("/mcp", read, "get_job_log", **args).json()["result"]
        self.assertNotIn("worker_control", plain["content"][0]["text"])
        original = dict(action="run", active=False, result="success", detail=detail)
        for change in (dict(active=True), dict(action="events"), dict(result="running"), dict(detail=legacy),
                       dict(detail=dict(detail, count=2)), dict(detail=dict(detail, worker_version="mixed")),
                       *(dict(detail=dict(legacy, workerControl=v)) for v in (True, None, "vmos_session_v2"))):
            Job.objects.filter(pk=job.pk).update(**(original | change))
            self.assertNotIn("worker_control", self.call("get_job_log", **args), change)

    def test_metadata_counts_recovery_inputs_only_from_explicit_single_run_routes(self):
        detail = dict(id="grass", count=1, worker_version="b"*64)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                 result="success", detail=detail)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True, metadata_only=True)
        for change in ({}, dict(routes=None), dict(routes=[]), dict(routes={}, count=True), dict(routes={}, count=2),
                       dict(routes={}, worker_version="mixed"),
                       *(dict(routes={"agentInputs": n}) for n in (None, True, -1, 2**31, 1.5, "3"))):
            job.detail = detail | change
            job.save()
            self.assertNotIn("recovery_inputs", self.call("get_job_log", **args))
        for routes, expected in (({}, 0), ({"agentInputs": 4}, 4)):
            job.detail = dict(detail, routes=routes)
            job.save()
            log = self.call("get_job_log", **args)
            self.assertEqual(log["recovery_inputs"], expected)
            self.assertNotIn("retry_of", log)
            self.assertNotIn("retry_unverified", log)
        for flag in ("inspect_frames", "metadata_only"):
            self.assertNotIn("recovery_inputs", self.call("get_job_log", **(args | {flag: False})))
        job.active = True
        job.save()
        self.assertNotIn("recovery_inputs", self.call("get_job_log", **args))

    def test_retry_origin_requires_an_earlier_closed_run_in_the_same_grant_and_stage(self):
        prior = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                   result="incomplete", detail=dict(id="grass", count=1))
        origin = str(prior.pk)
        job = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False, result="success",
                                 detail=dict(id="grass", count=1, retryOf=origin, worker_version="a"*64, routes={}))
        self.grant.job_ids = [origin, str(job.pk)]
        self.grant.save()
        args = dict(job_id=str(job.pk), inspect_frames=True, metadata_only=True)
        log = self.call("get_job_log", **args)
        self.assertEqual(log["retry_of"], origin)
        self.assertNotIn("retry_unverified", log)
        original = dict(tenant=self.t, actor=self.owner, action="run", active=False, updated=prior.updated, detail=prior.detail)
        for change in (dict(tenant=self.other), dict(actor=self.u), dict(action="events"), dict(active=True),
                       dict(detail={"id": "stage2"}), dict(updated=job.created)):
            Job.objects.filter(pk=prior.pk).update(**(original | change))
            log = self.call("get_job_log", **args)
            self.assertIs(log["retry_unverified"], True)
            self.assertNotIn(origin, str(log))
        Job.objects.filter(pk=prior.pk).update(**original)
        self.grant.job_ids = [str(job.pk)]
        self.grant.save()
        for source in (origin, str(job.pk), "invalid", None):
            job.detail["retryOf"] = source
            job.save()
            log = self.call("get_job_log", **args)
            self.assertIs(log["retry_unverified"], True)
            self.assertNotIn("retry_of", log)

    def test_scope_retry_and_log(self):
        args = dict(stage_id="grass", nonce=str(uuid4()))
        self.t.provider, self.t.device, self.t.label, self.t.signature = "vmos", "v08", "phone", b"role"
        self.t.save()
        with patch("portal.dispatch.check_heartbeat"), patch("portal.dispatch.wake") as wake, \
                patch("portal.jobs.lease_current", return_value=True):
            self.call("start_test_run", error=True, stage_id="other", nonce=str(uuid4()))
            summary = self.call("start_test_run", **args)
            self.assertEqual(self.call("start_test_run", **args), summary)
            self.call("retry_test_run", error=True, job_id=summary["job_id"], **args)
            self.call("retry_test_run", error=True, job_id=str(uuid4()), stage_id="grass", nonce=str(uuid4()))
            self.call("start_test_run", error=True, stage_id="stage2", nonce=args["nonce"])
            self.call("start_test_run", error=True, stage_id="grass", nonce=str(uuid4()))
        wake.assert_called_once()
        job = Job.objects.get(pk=summary["job_id"])
        self.assertEqual(job.detail["count"], 3)
        job.detail["worker_version"] = "a"*64
        job.save()
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.job_ids, [summary["job_id"]])
        log = self.call("get_job_log", job_id=summary["job_id"])
        self.assertEqual(log["worker_version"], "a"*64)
        self.assertNotIn("remaining_rounds", log)
        other = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False)
        self.call("get_job_log", error=True, job_id=str(other.pk))
        with patch.object(jobs, "stop_test_run", return_value=Job.objects.get(pk=summary["job_id"])) as stop:
            self.call("stop_test_run", error=True, job_id=str(other.pk))
            stop.assert_not_called()
            self.call("stop_test_run", job_id=summary["job_id"])
            stop.assert_called_once()

    def test_short_batch_preserves_nonce_count_and_grant_limit(self):
        self.t.provider, self.t.device, self.t.label, self.t.signature = "vmos", "v08", "phone", b"role"
        self.t.save()
        args = dict(stage_id="grass", nonce=str(uuid4()))
        with patch("portal.dispatch.check_heartbeat"), patch("portal.dispatch.wake") as wake, \
                patch("portal.jobs.lease_current", return_value=True):
            self.call("start_test_run", error=True, **args, rounds=4)
            self.assertTrue(self.rpc(name="get_test_scope", rounds=1).json()["result"]["isError"])
            for invalid in (0, True, -1, 1.5, "1"):
                with self.assertRaises(jobs.Problem):
                    jobs.start_test_run(self.owner, self.t.pk, "grass", invalid, uuid4(), self.grant)
            summary = self.call("start_test_run", **args, rounds=1)
            self.assertEqual(summary["count"], 1)
            self.assertEqual(self.call("start_test_run", **args, rounds=1), summary)
            self.call("start_test_run", error=True, **args, rounds=2)
            self.call("start_test_run", error=True, **args)
        wake.assert_called_once()
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.rounds, 3)
        self.assertEqual(self.grant.used_rounds, 1)

    def test_new_batch_after_nine_rounds_with_same_grant(self):
        self.t.provider, self.t.device, self.t.label, self.t.signature = "vmos", "v08", "phone", b"role"
        self.t.save()
        self.grant.job_ids = [str(Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False).pk)
                              for _ in range(3)]
        self.grant.save()
        with patch("portal.dispatch.check_heartbeat"), patch("portal.dispatch.wake") as wake, \
                patch("portal.jobs.lease_current", return_value=True):
            self.call("start_test_run", stage_id="grass", nonce=str(uuid4()))
        wake.assert_called_once()
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.used_rounds, 12)

    def test_cost_threshold_before_next_batch(self):
        prior = Job.objects.create(tenant=self.t, actor=self.owner, action="run", active=False,
                                   detail={"usage": {"1": {"micro_usd": 50}, "2": {"micro_usd": 30}}})
        self.grant.job_ids = [str(prior.pk)]
        self.grant.budget_micro_usd = 80
        self.grant.save()
        with patch.object(jobs, "start_test_run") as start:
            self.call("start_test_run", error=True, stage_id="grass", nonce=str(uuid4()))
            start.assert_not_called()
