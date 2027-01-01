from copy import deepcopy
import json
from unittest import TestCase
from uuid import uuid4

from scripts.dorapo_reuse import compare_trials


def play(slot, card="6", strategy="tactics"):
    hand = ["9", "J", "K"]
    hand.insert(slot-1, card)
    row = dict(round=1, seq=1, enabled=[1, 2, 3, 4], team="mixed", hand=hand, field=["2", "3", "4", "5"],
               strategy=strategy, reason="rank", rank=card, slot=slot, outcome="seen_on_field")
    if strategy == "tactics":
        row.update(cpu_only=False, skills=["none"] * 4, protected=[], fusion_target=False)
    return row


def trial(i):
    source = "model" if i == 1 else "replay"
    tap = dict(round=1, seq=4, frame=233, x=401, y=304, count=1,
               target="$difficulty", source=source, source_key="a"*32)
    trace = dict(round=1, key=tap["source_key"], kind=source+"_verified", action="tap")
    return dict(job_id=str(uuid4()), id="scan-"+"e"*24, worker_version="b"*64, action="run",
                created=f"2027-01-01T0{i}:00:00Z", updated=f"2027-01-01T0{i}:01:00Z",
                count=1, done=1, sent=1, verified=1, victories=1, active=False, result="success", phase="off", assisted=False,
                plays=[play(i)], plays_truncated=False, reuse_trace=[trace], reuse_truncated=False,
                incidents=[dict(phase="selection", incident_id=100+i, selections=[tap])], moreIncidents=False)


class TestTrialReuse(TestCase):
    def setUp(self):
        self.a, self.b, self.c = self.jobs = [trial(i) for i in (1, 2, 3)]

    def test_teaching_and_decision_are_separate_and_bounded(self):
        self.b["victories"] = 0
        self.c["private"] = "PRIVATE"*3000
        copy = deepcopy(self.jobs)
        result = compare_trials(*self.jobs)
        self.assertEqual(self.jobs, copy)
        self.assertEqual(result["scope"], "diagnostic_only")
        self.assertEqual(result["link_scope"], "same_transition_only")
        self.assertEqual(result["policy_source"], "current_code")
        self.assertFalse(result["configuration_known"])
        self.assertEqual(result["outcomes"], ["complete"]*3)
        self.assertEqual(result["teaching"]["second"]["status"], "linked")
        self.assertEqual(result["teaching"]["third"]["revisit"]["incident_id"], 103)
        first = dict(trial=1, source="model")
        self.assertEqual(result["reuse_links"], dict(second=[first], third=[first, dict(trial=2, source="replay")]))
        move = result["decision"]
        self.assertEqual(move["change"], "same_rank_moved")
        self.assertEqual(move["slots"], [1, 3])
        self.assertTrue(move["old_rank_present"])
        self.assertFalse(move["old_pick_selected"] or move["old_slot_same_rank"])
        self.assertIsNone(move["context_changed"]["low_hp"])
        self.assertIsNone(move["old_slot_tied"])
        self.assertLess(len(json.dumps(result)), 2048)
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertNotIn("score", result)

    def test_replay_precedents_do_not_claim_teaching(self):
        self.a["incidents"][0]["selections"][0]["source"] = "replay"
        self.a["reuse_trace"][0]["kind"] = "replay_verified"
        result = compare_trials(*self.jobs)
        first = dict(trial=1, source="replay")
        self.assertEqual(result["reuse_links"], dict(second=[first], third=[first, dict(trial=2, source="replay")]))
        self.assertEqual(result["teaching"]["second"]["status"], "replay_only")
        self.assertEqual(result["teaching"]["third"]["status"], "replay_only")

    def test_second_can_teach_third_independently(self):
        self.b["incidents"][0]["selections"][0]["source"] = "model"
        self.b["reuse_trace"][0]["kind"] = "model_verified"
        self.a["result"] = "error"
        result = compare_trials(*self.jobs)
        self.assertEqual(result["reuse_links"], dict(second=[], third=[dict(trial=2, source="model")]))
        self.assertEqual(result["teaching"]["third"]["status"], "run_unverified")
        self.a["result"] = "success"
        self.assertEqual(compare_trials(*self.jobs)["reuse_links"]["second"], [])
        self.c["assisted"] = True
        self.assertEqual(compare_trials(*self.jobs)["reuse_links"], dict(second=[], third=[]))

    def test_unverified_second_preserves_only_first_to_third(self):
        trace = self.b["reuse_trace"][0]
        tap = self.b["incidents"][0]["selections"][0]
        expected = dict(second=[], third=[dict(trial=1, source="model")])
        for change in (dict(reuse_truncated=True), dict(moreIncidents=True), dict(plays_truncated=True),
                       dict(active=True), dict(operator_checked=True), dict(incidents=self.b["incidents"] * 2),
                       dict(reuse_trace=[trace, dict(trace, kind="model_verified")]),
                       dict(reuse_trace=[dict(trace, kind="model_verified")]),
                       dict(reuse_trace=[dict(trace, action="back")])):
            jobs = deepcopy(self.jobs)
            jobs[1].update(change)
            self.assertEqual(compare_trials(*jobs)["reuse_links"], expected, change)
        for change in (dict(target="row_context"), dict(source="rule", reference_id=101),
                       dict(source="model"), dict(count=2), dict(source_key="f"*32)):
            self.b["incidents"][0]["selections"][0] = dict(tap, **change)
            self.assertEqual(compare_trials(*self.jobs)["reuse_links"], expected, change)

    def test_common_unrelated_step_never_certifies_the_target(self):
        b = self.b
        b["reuse_trace"].append(dict(b["reuse_trace"][0], key="c"*32))
        b["incidents"][0]["selections"][0]["source_key"] = "c"*32
        evidence = compare_trials(*self.jobs)["teaching"]["second"]
        self.assertTrue(evidence["trace_match"])
        self.assertEqual(evidence["status"], "replay_only")
        self.assertEqual(compare_trials(*self.jobs)["reuse_links"],
                         dict(second=[], third=[dict(trial=1, source="model")]))
        b["reuse_trace"][1]["action"] = "back"
        self.assertEqual(compare_trials(*self.jobs)["teaching"]["second"]["status"], "trace_mismatch")
        self.b["incidents"][0]["selections"][0]["count"] = 2
        self.assertEqual(compare_trials(*self.jobs)["teaching"]["second"]["status"], "selection_unverified")

    def test_duplicate_or_absent_trace_does_not_match(self):
        unrelated = dict(self.b["reuse_trace"][0], key="f"*32)
        self.b["reuse_trace"].extend([unrelated, unrelated])
        self.assertEqual(compare_trials(*self.jobs)["teaching"]["second"]["status"], "linked")
        self.assertEqual(compare_trials(*self.jobs)["reuse_links"]["second"], [dict(trial=1, source="model")])
        self.b["reuse_trace"] *= 2
        item = compare_trials(*self.jobs)["teaching"]["second"]
        self.assertIsNone(item["trace_match"])
        self.assertEqual(item["status"], "trace_mismatch")
        self.b["reuse_trace"] = []
        self.assertFalse(compare_trials(*self.jobs)["teaching"]["second"]["trace_match"])
        self.b["reuse_truncated"] = True
        self.assertEqual(compare_trials(*self.jobs)["teaching"]["second"]["status"], "missing_or_truncated_trace")
        self.assertEqual(compare_trials(*self.jobs)["decision"]["status"], "recomputed")

    def test_legacy_tap_and_rule_do_not_substitute_for_the_model_link(self):
        tap = self.a["incidents"][0]["selections"][0]
        del tap["source_key"]
        self.assertEqual(compare_trials(*self.jobs)["teaching"]["second"]["status"], "replay_only")
        self.assertEqual(compare_trials(*self.jobs)["reuse_links"],
                         dict(second=[], third=[dict(trial=2, source="replay")]))
        self.c["incidents"][0]["selections"][0].update(source="rule", reference_id=101)
        self.assertEqual(compare_trials(*self.jobs)["teaching"]["third"]["status"], "rule_reference")

    def test_other_inputs_are_compared_with_unknown_hp_separate(self):
        self.c["plays"][0].update(skills=["none", "unknown", "none", "none"], fusion_target=True)
        move = compare_trials(*self.jobs)["decision"]
        self.assertEqual(move["context_changed"], dict(skills=True, low_hp=None, protected=False, fusion_target=True))
        self.a["plays"][0].update(low_hp=False)
        self.c["plays"][0].update(low_hp=True)
        self.assertTrue(compare_trials(*self.jobs)["decision"]["context_changed"]["low_hp"])
        self.c["plays"][0].update(team="cpu")
        self.assertEqual(compare_trials(*self.jobs)["decision"]["status"], "different_strategy_or_team")

    def test_separate_conditions_and_malformed_metadata(self):
        for changes, error in ((dict(id="other"), "different_stage"), (dict(action="events"), "expected_single_runs"),
                               (dict(worker_version="c"*64), "unknown_or_mixed_worker"),
                               (dict(memory_start={}), "unknown_or_mixed_configuration"),
                               (dict(job_id=self.a["job_id"]), "duplicate_job"),
                               (dict(created=self.a["created"]), "unknown_order")):
            self.assertEqual(compare_trials(self.a, dict(self.b, **changes), self.c)["error"], error)
        for change, expected in ((dict(result="error"), "failed"), (dict(done=True), "unverified"),
                                 (dict(outcome_unknown=True), "unverified"), (dict(verified=0), "unverified"),
                                 (dict(moreIncidents=True), "truncated"), (dict(operator_checked=True), "assisted")):
            result = compare_trials(self.a, dict(self.b, **change), self.c)
            self.assertEqual(result["outcomes"][1], expected)
            self.assertEqual(result["teaching"]["second"]["status"], "run_unverified")
            self.assertEqual(result["teaching"]["third"]["status"], "linked")
        reviewed = compare_trials(*self.jobs, outcome_review=lambda job: job is self.a)
        self.assertEqual(reviewed["outcomes"][0], "outcome_review")
        self.assertEqual(reviewed["decision"]["status"], "run_unverified")

    def test_unverified_or_incomplete_first_play_cannot_be_replaced_by_a_later_one(self):
        third = self.c["plays"][0]
        self.c["plays"].append(dict(third, seq=2))
        self.c.update(sent=2, verified=2)
        for field in ("skills", "protected", "fusion_target", "cpu_only", "team", "enabled"):
            self.c["plays"][0] = {k: v for k, v in third.items() if k != field}
            self.assertIn(compare_trials(*self.jobs)["decision"]["status"], ("unverified", "run_unverified"))
        for change in (dict(outcome="unverified"), dict(slot=1, rank="9"), dict(reason="skill"), dict(seq=2)):
            self.c["plays"][0] = dict(third, **change)
            self.assertIn(compare_trials(*self.jobs)["decision"]["status"], ("unverified", "run_unverified"))
        self.c["plays"][0] = dict(third, cpu_only=True)
        self.assertEqual(compare_trials(*self.jobs)["decision"]["status"], "different_strategy_or_team")
        self.c["plays_truncated"] = True
        result = compare_trials(*self.jobs)
        self.assertEqual(result["outcomes"][2], "missing_or_truncated_plays")
        self.assertEqual(result["teaching"]["third"]["status"], "run_unverified")
        self.assertEqual(result["teaching"]["second"]["status"], "linked")

    def test_all_three_runs_require_every_play_in_order(self):
        for i in range(3):
            for change, status in ((dict(outcome="unverified"), "play_unverified"),
                                   (dict(round=2), "invalid_play_order"), (dict(seq=1), "invalid_play_order")):
                jobs = deepcopy(self.jobs)
                later = dict(play(1), seq=2)
                later.update(change)
                jobs[i].update(plays=[play(1), later], sent=2, verified=2)
                result = compare_trials(*jobs)
                self.assertEqual(result["outcomes"][i], status)
                label = "second" if i < 2 else "third"
                self.assertEqual(result["teaching"][label]["status"], "run_unverified")
        self.b.update(sent=2, verified=2)
        self.assertEqual(compare_trials(*self.jobs)["outcomes"][1], "play_count_mismatch")
        self.b["plays"].append(dict(play(2), seq=2, enabled=[], strategy="recovery_agent", reason="recovery_agent"))
        result = compare_trials(*self.jobs)
        self.assertEqual(result["outcomes"][1], "recovery_unverified")
        self.assertEqual(result["assisted"], [False]*3)
        self.assertEqual(result["decision"]["status"], "recomputed")

    def test_configuration_and_assistance_are_not_inferred_from_success(self):
        for j in self.jobs:
            del j["assisted"]
            j["memory_start"] = dict(game_version="415", vision="v1", jev="j2", hints=False)
        self.c["assisted"] = 0
        result = compare_trials(*self.jobs)
        self.assertTrue(result["configuration_known"])
        self.assertEqual(result["assisted"], [None]*3)
        self.assertEqual(result["outcomes"], ["assistance_unknown"]*3)
        self.assertEqual(result["decision"]["status"], "recomputed")
        self.c["assisted"] = True
        result = compare_trials(*self.jobs)
        self.assertEqual(result["outcomes"][2], "assisted")
        self.assertEqual(result["decision"]["status"], "run_unverified")
        self.b["memory_start"]["game_version"] = "416"
        self.assertEqual(compare_trials(*self.jobs)["error"], "unknown_or_mixed_configuration")

    def test_native_policy_order_and_ties(self):
        self.a["plays"] = [play(2, strategy="policy")]
        self.c["plays"] = [play(2, strategy="policy")]
        self.assertEqual(compare_trials(*self.jobs)["decision"]["change"], "unchanged")
        self.c["plays"] = [play(1, card="A", strategy="policy")]
        move = compare_trials(*self.jobs)["decision"]
        self.assertEqual(move["change"], "different_rank")
        self.assertFalse(move["old_slot_tied"] or move["old_rank_present"])
        self.c["plays"][0]["hand"][1] = "6"
        self.assertTrue(compare_trials(*self.jobs)["decision"]["old_slot_tied"])
        self.c["plays"][0].update(slot=2, rank="6")
        self.assertEqual(compare_trials(*self.jobs)["decision"]["third"], "choice_mismatch")
