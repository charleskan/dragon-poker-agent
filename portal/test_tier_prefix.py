from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np
from django.test import SimpleTestCase

from drapo.quests import Quest
from drapo.vision_agent import RecoveryDecision
from .menu_session import MenuSession, Step, device_action
from .screen_log import ScreenLog
from .targets import binding, describe, digest, match_target
from .test_targets import menu
from .tier_prefix import match_return


class TierPrefixTest(SimpleTestCase):
    def setUp(self):
        self.log = SimpleNamespace(trace_selection=True, record_selections=Mock(), decision=Mock(), known=Mock())
        self.session = MenuSession()
        self.session.log = self.log
        self.session.phase = "event_run"
        self.session.shared_key = "event_run:shared-v1"
        self.quest = Quest("key", "event", "活動", 2, vmos_event=True)
        self.session.memory = Mock(quest=self.quest, entries={})
        self.labels = [f"Stage {i}" for i in range(9)]
        self.labels[4] = "ADVENTURE"
        self.lobby = menu(self.labels)
        self.listing = menu([f"Event {i}" for i in range(9)])
        self.first = self.tap("みんなと冒険開始！", 7, self.lobby)
        self.second = self.tap("$event", 8, self.listing)
        self.tier = self.tap("$difficulty", 9, self.listing)

    def tap(self, name, seq, image, replay=None):
        action = RecoveryDecision("tap", None, None, None, points=(730, 495),
                                  target_box=(40, 460, 960, 535), target=name)
        edge = None if replay else describe(action, image)
        self.session.pending = Step(self.session.shared_key, "tap", bytes([seq]), replay=replay,
                                    edge=edge, origin="local" if replay else "model")
        frame = SimpleNamespace(number=seq * 3, image=image, captured=self.session.clock())
        self.session.note_selection(action, frame, device_action(action.gesture()), seq)
        self.assertFalse(self.session.selection_incomplete)
        return self.session.pending

    def observe(self, *steps, cue="battle"):
        self.log.tier_prefix = None
        self.session.completed = [(step, following.vector) for step, following in zip(steps, steps[1:])]
        self.session.pending = steps[-1]
        self.assertTrue(self.session.observed(cue))
        return self.log.tier_prefix

    def test_selection_links_only_its_own_verified_tap(self):
        log = ScreenLog(None, "")
        log.round = "1"
        self.log.record_reuse = log.record_reuse
        memory = self.session.memory
        memory.tenant.pk, memory.version = uuid4(), "42"
        key = ("scope", "cue", "tap", "battle")
        swipe = ("scope", "cue", "swipe", "battle")
        memory.counts, memory.confirmed, memory.borrowed = {}, {key, swipe}, set()

        def learn(source, vector, *args, **kwargs):
            if vector == b"model":
                memory.counts["verified"] = 1
            return key

        def step(seq, origin, source, **extra):
            receipt = dict(seq=seq, source=source)
            if source == "rule":
                receipt.update(source_key="a"*32, reference_id=42)
            return Step("scope", "tap", origin.encode(), origin=origin,
                        selection=(("$difficulty",), receipt, self.listing, None), **extra)

        memory.learn.side_effect = learn
        self.observe(step(1, "model", "model"), step(2, "model", "model"),
                     step(3, "local", "replay", replay=key),
                     step(4, "local", "replay", replay=("entry", 55)),
                     step(5, "local", "model", replay=key),
                     replace(step(6, "local", "replay", replay=swipe), action="swipe"),
                     step(7, "rule", "rule"))
        token = log.reuse_trace[0]["key"]
        self.assertEqual(list(log.reuse_trace)[:-1], [
            dict(round=1, action="tap", key=token, kind=kind)
            for kind in ("model_verified", "replay_verified", "replay_verified")
        ])
        self.assertEqual(log.reuse_trace[-1]["action"], "swipe")
        receipts = [selection[1] for selection in self.log.record_selections.call_args.args[0]]
        self.assertEqual([r.get("source_key") for r in receipts], [token, None, token, None, None, None, "a"*32])
        self.assertEqual(receipts[-1]["reference_id"], 42)

    def test_matches_only_the_returned_entrance_and_preserves_the_selection(self):
        prior = Step("loadout", "swipe", b"vector")
        prefix = self.observe(prior, self.first, self.second, self.tier, self.tap("部屋作成", 10, self.listing))
        self.assertEqual((prefix.seq, prefix.x, prefix.y), (9, 394, 594))
        self.assertEqual(prefix.event, self.second.edge["template"])
        self.assertIsNone(prefix.switch)
        self.assertIs(self.log.record_selections.call_args.args[0][0], self.tier.selection)
        with patch("portal.tier_prefix.match_target", wraps=match_target) as match:
            self.assertEqual(match_return(prefix, self.lobby), "matched")
            match.assert_called_once()
        self.assertEqual(match_return(prefix, np.zeros_like(self.lobby)), "changed")
        self.labels[5] = self.labels[4]
        self.assertEqual(match_return(prefix, menu(self.labels)), "ambiguous")
        self.assertEqual(match_return(prefix, None), "missing")

    def test_one_acknowledged_public_switch_between_entrance_and_event(self):
        first = self.tap("みんなと冒険開始！", 6, self.lobby)
        switch = self.tap("→", 7, self.listing)
        self.session.memory.entries["entry", 1] = (b"", dict(switch.edge, bound="common"))
        replay = self.tap("", 7, self.listing, ("entry", 1))
        for step in (switch, replay):
            prefix = self.observe(first, step, self.second, self.tier)
            self.assertEqual(prefix.switch, switch.edge["template"])
            with patch("portal.tier_prefix.match_target", wraps=match_target) as match:
                self.assertEqual(match_return(prefix, self.lobby), "matched_switch")
                match.assert_called_once()
        for invalid in (replace(switch, origin=None), replace(switch, source="loadout"),
                        replace(switch, vector=self.second.vector), replace(switch, tap_ack=(6, switch.edge)),
                        replace(switch, tap_ack=(7, dict(switch.edge, template=b""))),
                        self.tap("$deck", 7, self.listing)):
            prefix = self.observe(first, invalid, self.second, self.tier)
            self.assertNotIn(match_return(prefix, self.lobby), ("matched", "matched_switch"))

    def test_replay_resolves_the_actual_entry_and_bound_event(self):
        event = dict(self.second.edge, bound=binding("$event", self.quest), example=digest(self.quest.jp))
        self.session.memory.entries = {("entry", 3): (b"", self.first.edge), ("sibling", 4): (b"", event)}
        first = self.tap("", 7, self.lobby, ("related", 3))
        second = self.tap("", 8, self.listing, ("sibling", 4))
        self.assertEqual(match_return(self.observe(first, second, self.tier), self.lobby), "matched")
        event["bound"] = binding("$event", replace(self.quest, jp="其他活動"))
        self.assertEqual(match_return(self.observe(first, second, self.tier), self.lobby), "event")

    def test_unbound_local_event_requires_a_direct_stage_scope(self):
        self.session.memory._scopes.return_value = ("shared", "private")
        second = replace(self.second, source="loadout:1:2", origin="local", replay=("private", "key", "tap", "#1"))
        self.assertEqual(match_return(self.observe(self.first, second, self.tier), self.lobby), "matched")
        other = replace(second, replay=("other", "key", "tap", "#1"))
        self.assertEqual(match_return(self.observe(self.first, other, self.tier), self.lobby), "event")

    def test_requires_contiguous_acks_and_both_specific_templates(self):
        for first, second, reason in (
                (replace(self.first, detour=True), self.second, "sequence"),
                (replace(self.first, tap_ack=None), self.second, "sequence"),
                (replace(self.first, tap_ack=(6, self.first.edge)), self.second, "sequence"),
                (self.first, replace(self.second, action="swipe"), "sequence"),
                (self.tap("出発する", 7, self.lobby), self.second, "entrance"),
                (self.first, self.tap("みんなと冒険開始！", 8, self.listing), "event"),
                (self.first, replace(self.second, tap_ack=(8, dict(self.second.edge, template=b""))), "template")):
            with self.subTest(reason=reason):
                self.assertEqual(match_return(self.observe(first, second, self.tier), self.lobby), reason)

    def test_only_traced_battle_with_one_difficulty(self):
        steps = self.first, self.second, self.tier
        self.assertIsNone(self.observe(*steps, cue="menu"))
        self.assertIsNone(self.observe(*steps, self.tier))
        self.assertIsNone(self.observe(self.first, self.second))
        self.log.trace_selection = False
        self.assertIsNone(self.observe(*steps))
        self.assertEqual(match_return(None, self.lobby), "missing")
