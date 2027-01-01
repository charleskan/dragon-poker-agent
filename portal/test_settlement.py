from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import TestCase

from drapo.quests import CATALOGUE
from drapo.vision_agent import RecoveryDecision
from .menu_session import NavigationIncomplete
from .models import Tenant
from .settlement import confirm_return_menu, split_next, split_tap_point
from .visual_memory import Memory
from .vmos_route import V08Route


class SettlementReplay(TestCase):
    def test_result_risk_preserves_denials_and_separates_noise(self):
        from .menus import SESSION_CONFLICT, UNSAFE, protected_game, result_content_risk

        for parts, expected in (
            (("次へ", "もう一回"), None),
            (("引き", "継ぎコード"), "credentials"),
            (("別の端末",), "conflict"),
            (("竜石", "を使う"), "charge"),
            (("アカウント",), "account"),
            (("アカ", "ウント"), "unsafe_text"),
            (("!", "@", "!"), "symbol"),
            (("a", "@", "b"), "symbol_joined"),
            (("!@!",), "symbol_joined"),
            (("a@b.test",), "credentials"),
            (("@", "購入"), "charge"),
        ):
            with self.subTest(expected=expected, parts=parts):
                rows = [{"text": t} for t in parts]
                risk = result_content_risk(rows)
                full = "".join(parts)
                self.assertEqual(risk, expected)
                self.assertEqual(bool(risk), bool(protected_game(rows) or SESSION_CONFLICT.search(full)
                                                  or UNSAFE.search(full)))

    def setUp(self):
        self.tenant = Tenant.objects.create(name="T", provider="vmos", handover={"vmos": {"installed_code": 42}})
        self.reward, self.menu, self.unknown = np.random.default_rng(3).integers(
            0, 255, (3, 1200, 540, 3), dtype=np.uint8)
        self.tap = RecoveryDecision("tap", None, None, None, points=(500, 700),
                                    target_box=(400, 650, 600, 750), win_box=(300, 300, 700, 400))
        route = self.route()
        with patch("drapo.vision_agent.recover", side_effect=[self.tap, RecoveryDecision("victory", None, None, None)]):
            route.menu_session.acknowledge(self.read(route, self.reward, 1))
            self.assertEqual(self.read(route, self.menu, 2).choice, "victory")
            route.menu_session.observed("menu")
        route.memory.flush()

    def route(self):
        quest = CATALOGUE["grass"]
        route = V08Route(Memory(self.tenant, {}, quest, goals=V08Route.goals({})), None, quest)
        route.battle_seen = True
        route.menu_session.clock = lambda: 1.
        return route

    def read(self, route, image, seq):
        frame = SimpleNamespace(image=image, number=seq, captured=seq)
        return route.menu_session.accept(route.request(frame, True, 50)())

    def test_confirmed_result_and_return_replay_across_jobs(self):
        route = self.route()
        with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")), self.assertNumQueries(0):
            route.menu_session.acknowledge(self.read(route, self.reward, 1))
            self.assertEqual(self.read(route, self.menu, 2).choice, "victory")
            self.assertEqual(route.memory.counts["result_replays"], 2)
            route.menu_session.observed("menu")
            route.menu_session.progress()
            self.assertIsNone(route.menu_session.pending)

    def test_private_return_reuses_menu_without_reusing_outcome(self):
        self.tenant.signature = b"role"
        route = self.route()
        frame = SimpleNamespace(image=self.menu, number=2, captured=2)
        with patch("drapo.vision_agent.recover", side_effect=[self.tap, RecoveryDecision("victory", None, None, None)]):
            route.menu_session.acknowledge(self.read(route, self.unknown, 1))
            self.assertEqual(route.request(frame, True, 50)().choice, "victory")
            confirm_return_menu(route.memory, route.menu_session)
        self.assertEqual(route.memory.counts["win_menu_learned"], 1)
        route.memory.flush()
        for loss in (False, True):
            route = self.route()
            route.battle_seen, route.loss_return = not loss, loss
            session = route.menu_session
            tap = replace(self.tap, win_box=(), target="次へ") if loss else self.tap
            with patch("drapo.vision_agent.recover", return_value=tap):
                session.acknowledge(self.read(route, self.unknown, 1))
            with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")):
                self.assertEqual(route.request(frame, not loss, 50)().choice, "finish" if loss else "victory")
            self.assertEqual(session.replay[2:], ("finish", "menu"))
            confirm_return_menu(route.memory, session)
            self.assertEqual(route.memory.counts["loss_menu_replayed" if loss else "win_menu_replayed"], 1)
        for actor, battle, retry in ((b"other", True, False), (b"role", False, False), (b"role", True, True)):
            self.tenant.signature = actor
            route = self.route()
            route.battle_seen = battle
            with patch("drapo.vision_agent.recover", side_effect=[self.tap, RecoveryDecision("stop", None, None, None)]):
                route.menu_session.acknowledge(self.read(route, self.unknown, 1))
                route.recheck_return = retry
                self.assertEqual(self.read(route, self.menu, 2).choice, "stop")

    def test_same_button_and_return_do_not_prove_a_win(self):
        lost = self.reward.copy()
        lost[360:480] = 0
        for battle, start, end in ((False, self.reward, self.menu), (True, lost, self.menu),
                                   (True, self.reward, self.unknown)):
            route = self.route()
            route.battle_seen = battle
            with patch("drapo.vision_agent.recover", return_value=RecoveryDecision("stop", None, None, None)):
                proposed = self.read(route, start, 1)
                if not battle or start is lost:
                    self.assertEqual(proposed.choice, "stop")
                    self.assertIsNone(route.menu_session.replay)
                    continue
                route.menu_session.acknowledge(proposed)
                self.assertEqual(self.read(route, end, 2).choice, "stop")

    def test_reconnect_without_positive_evidence_never_credits_a_win(self):
        route = self.route()
        lost = self.reward.copy()
        lost[360:480] = 0
        verdict = RecoveryDecision("victory", None, None, None, win_box=self.tap.win_box)
        with patch("drapo.vision_agent.recover", return_value=verdict) as model:
            self.assertEqual(self.read(route, lost, 1).choice, "stop")
            self.assertEqual(model.call_args.kwargs["hint"], "")
            route.menu_session.discard_frames()
            self.assertEqual(self.read(route, self.menu, 2).choice, "stop")
        self.assertFalse(route.memory.changes)

    def test_live_replay_rechecks_the_proof_before_input(self):
        route = self.route()
        tap = self.read(route, self.reward, 1)
        lost = self.reward.copy()
        lost[360:480] = 0
        self.assertIsNone(route.menu_session.live_tap(tap, lost))
        self.assertFalse(route.menu_session.win_confirmed)

    def test_model_tap_tolerates_background_motion_but_not_lost_proof(self):
        route = self.route()
        session = route.menu_session
        with patch.object(route.memory, "recommend", return_value=None), patch(
                "drapo.vision_agent.recover", return_value=self.tap):
            tap = self.read(route, self.reward, 1)
            changed = self.reward.copy()
            changed[500:710] = 0
            self.assertEqual(session.live_tap(tap, changed), tap)
            changed[360:480] = 0
            self.assertIsNone(session.live_tap(tap, changed))
            tap = self.read(route, self.reward, 2)
            with self.assertRaises(NavigationIncomplete):
                session.live_tap(tap, changed)
        self.assertFalse(session.win_confirmed)

    def test_no_unlocated_or_old_gesture_replay_after_confirmed_win(self):
        for action, points in (("tap", (200, 400)), ("swipe", (200, 400, 300, 200)), ("back", ())):
            with self.subTest(action=action):
                route = self.route()
                session = route.menu_session
                session.win_confirmed = True
                key = ("old", "cue", action, "menu")
                route.memory.edges[key] = {}
                with patch.object(route.memory, "recommend", return_value=(action, "menu", None, points, key)), patch(
                        "drapo.vision_agent.recover", return_value=RecoveryDecision("stop", None, None, None)) as model:
                    self.assertEqual(self.read(route, self.reward, 1).choice, "stop")
                    model.assert_called_once()
                    self.assertIsNone(session.replay)

    def test_model_cannot_use_a_button_as_a_reusable_win(self):
        for tap in (replace(self.tap, win_box=()), replace(self.tap, win_box=self.tap.target_box)):
            route = self.route()
            with patch.object(route.memory, "recommend", return_value=None), patch(
                    "drapo.vision_agent.recover", return_value=tap):
                self.assertEqual(self.read(route, self.unknown, 1).choice, "stop")
                self.assertFalse(route.menu_session.win_confirmed)

    def test_gain_only_next_requires_single_button_and_never_confirms_victory(self):
        route = self.route()
        session = route.menu_session
        gain = replace(self.tap, gain_box=self.tap.win_box, win_box=(), target="次へ",
                       points=(500, 935), target_box=(380, 910, 620, 960))
        with patch.object(route.memory, "recommend", return_value=None), patch(
                "drapo.vision_agent.recover", side_effect=[replace(gain, target="再挑戦"), gain]):
            self.assertEqual(self.read(route, self.unknown, 1).choice, "stop")
            self.assertEqual(self.read(route, self.unknown, 2), gain)
        with patch("portal.vmos_panels.seen", side_effect=[True, False]):
            self.assertIsNone(session.live_tap(gain, self.unknown))
        with patch("portal.vmos_panels.seen", return_value=True):
            self.assertEqual(session.live_tap(gain, self.unknown), gain)
        session.acknowledge(gain)
        session.discard_frames()
        self.assertFalse(session.predictions)
        self.assertTrue(session.neutral_return)
        self.assertFalse(session.win_confirmed)
        self.assertFalse(route.memory.changes)
        from .settlement import next_page_point
        from .vmos_panels import BOXES, crop, feature
        before = session.before.image
        refs = [feature(crop(before, box)) for box in BOXES["results"]]
        followup = before.copy()
        followup[120:720] = 0
        with patch("portal.vmos_panels.patterns", return_value={"results": refs}):
            self.assertEqual(next_page_point(session, followup, route.memory), session.pending.points)
            self.assertIsNone(next_page_point(session, before, route.memory))
            for top, bottom in ((120, 220), (500, 600)):
                mixed = followup.copy()
                mixed[top:bottom] = before[top:bottom]
                self.assertIsNone(next_page_point(session, mixed, route.memory))
            other = followup.copy()
            other[730:980] = 0
            self.assertIsNone(next_page_point(session, other, route.memory))
            duplicate = followup.copy()
            duplicate[300:360, 205:335] = before[1092:1152, 205:335]
            self.assertIsNone(next_page_point(session, duplicate, route.memory))
            moved = followup.copy()
            moved[1092:1152] = 0
            moved[1092:1152, 340:470] = before[1092:1152, 205:335]
            memory = route.memory
            memory.signature = b"role"
            self.assertIsNone(next_page_point(session, moved, memory))
            key = (memory._scopes(route.results_key)[0], "next", "tap", "menu")
            memory._store_edge(key, session.pending.edge.copy())
            memory._record(key, b"", None)
            self.assertEqual(next_page_point(session, moved, memory), (750, 935))
            for top, bottom in ((120, 220), (500, 600)):
                mixed = moved.copy()
                mixed[top:bottom] = before[top:bottom]
                self.assertIsNone(next_page_point(session, mixed, memory))
            for top, bottom in ((820, 980), (1092, 1152)):
                hidden = moved.copy()
                hidden[top:bottom] = 0
                self.assertIsNone(next_page_point(session, hidden, memory))
            duplicate = moved.copy()
            duplicate[1092:1152, 50:180] = before[1092:1152, 205:335]
            self.assertIsNone(next_page_point(session, duplicate, memory))
            memory.borrowed[key] = 1
            self.assertIsNone(next_page_point(session, moved, memory))

    def test_private_central_teacher_survives_reload_without_teaching_victory(self):
        from .settlement import central_next, confirm_neutral_next
        from .targets import describe
        from .visual_memory import menu_vector
        from .vmos_panels import BOXES, crop, feature

        self.tenant.signature = b"role"
        route = self.route()
        tap = replace(self.tap, points=(500, 935), target="次へ", win_box=(), target_box=(380, 910, 620, 960))
        refs = [feature(crop(self.unknown, box)) for box in BOXES["results"]]
        self.enterContext(patch("portal.vmos_panels.patterns", return_value={"results": refs}))
        self.enterContext(patch.object(Memory, "recommend", return_value=None))
        scope = route.memory._scopes(route.results_key)[0]
        for i in (0, 10):
            anchor = (scope, str(i), "tap", "menu")
            route.memory._store_edge(anchor, describe(replace(tap, points=(500+i, 935)), self.unknown))
            route.memory._record(anchor, menu_vector(self.unknown), None)
        route.identity = SimpleNamespace(owns=lambda image: True)
        session = route.menu_session
        session.single_battle = True
        with patch("drapo.vision_agent.recover", return_value=tap) as model:
            self.assertEqual(self.read(route, self.unknown, 1), tap)
            model.assert_called_once()
        self.assertIs(session.live_tap(tap, self.unknown), tap)
        key, local = session.central_next
        self.assertFalse(key[0].startswith("g:"))
        self.assertEqual(key[2:], ("tap", "advanced"))
        self.assertNotIn(key, route.memory.confirmed)
        log = Mock()
        confirm_neutral_next(route.memory, log, key, "model", session.vector)
        log.record_reuse.assert_called_once_with(route.memory, key, "model_verified", "tap")
        route.memory.flush()
        for stale in (True, False):
            route = self.route()
            route.identity = SimpleNamespace(owns=lambda image: True)
            session = route.menu_session
            session.single_battle = True
            with patch("drapo.vision_agent.recover", side_effect=AssertionError("unexpected model")):
                decision = self.read(route, self.unknown, 1)
            self.assertEqual(decision, local)
            self.assertIsNone(session.replay)
            self.assertEqual(session.result_tap, "neutral")
            self.assertNotIn(key, route.memory.edges)
            if stale:
                route.memory.history[key].streak = 1
                self.assertIsNone(session.live_tap(decision, self.unknown))
                with patch("drapo.vision_agent.recover", return_value=tap) as model:
                    self.read(route, self.unknown, 2)
                    model.assert_called_once()
            else:
                self.assertIs(session.live_tap(decision, self.unknown), decision)
                session.acknowledge(decision)
                self.assertTrue(session.neutral_return)
                self.assertFalse(session.win_confirmed)
                confirm_neutral_next(route.memory, log, key, "local", session.vector)
                log.record_reuse.assert_called_with(route.memory, key, "replay_verified", "tap")
                self.assertFalse(route.memory.changes)
        self.tenant.signature = b"other"
        other = self.route()
        self.assertNotIn(key, other.memory.confirmed)
        self.assertNotEqual(central_next(other.memory, self.unknown)[0], key)

    def alternate_fixture(self):
        from .targets import describe
        from .vmos_panels import BOXES, crop, feature
        self.tenant.signature = b"role"
        route = self.route()
        route.identity = SimpleNamespace(owns=lambda image: image is self.unknown)
        next_tap = replace(self.tap, points=(735, 940), target="次へ", win_box=(), target_box=(610, 919, 860, 960))
        key = (route.memory._scopes(route.results_key)[0], "example", "tap", "menu")
        intermediate = (*key[:3], "#" + "a"*23)
        route.memory._store_edge(intermediate, describe(next_tap, self.unknown))
        route.memory._record(intermediate, b"", None)
        route.memory._store_edge(key, describe(next_tap, self.unknown))
        route.memory._record(key, b"", None)
        refs = [feature(crop(self.unknown, box)) for box in BOXES["results"]]
        refs[1] = feature(np.zeros_like(crop(self.menu, BOXES["results"][1])))
        self.enterContext(patch("portal.vmos_panels.patterns", return_value={"results": refs}))
        self.enterContext(patch.object(route.memory, "recommend", return_value=None))
        return route, key, next_tap

    def split_fixture(self):
        route, key, tap = self.alternate_fixture()
        self.assertIsNone(split_next(route.memory, self.unknown))
        self.enterContext(patch("portal.vmos_panels.reward_panel", return_value=False))
        decision = replace(tap, points=(741, 937), state="results_with_retry", intent="return_only",
                           level_progress=True, retry_box=(110, 919, 360, 960))
        anchor = split_next(route.memory, self.unknown)
        self.assertIs(anchor[0], route.memory.edges[key])
        self.assertEqual(anchor[1], tap.points)
        return route.memory, key, anchor, decision

    def test_split_model_must_match_the_private_button_on_either_side_without_learning(self):
        from .jev_menu import menu_image

        memory, _, anchor, decision = self.split_fixture()
        moved = np.roll(self.unknown, 270, axis=1)
        opposite = replace(decision, points=(241, 937), target_box=decision.retry_box, retry_box=decision.target_box)
        counts = memory.counts.copy()
        with self.assertNumQueries(0):
            for image, proposal, point in ((self.unknown, decision, (735, 940)), (moved, opposite, (235, 940))):
                match = split_next(memory, image)
                self.assertEqual(split_tap_point(memory, match, menu_image(image), image, proposal), point)
                self.assertNotEqual(proposal.points, point)
            self.assertIsNone(split_tap_point(memory, anchor, moved, moved, opposite))
        self.assertEqual(memory.counts, counts)

    def test_split_diagnostic_preserves_the_current_selection_and_omits_positions(self):
        from .replay_frame import _split_status
        from .settlement import split_candidate

        memory, _, anchor, _ = self.split_fixture()
        with (patch("portal.replay_frame.Memory", return_value=memory),
              patch("portal.result_return._split_rejection", return_value="marker")):
            self.assertEqual(_split_status(None, self.unknown),
                             {"split_current_only": "matched", "split_guard_current_only": "pre_marker"})
        def rejected(image, selected, *, diagnostic):
            diagnostic.update(split_mark="prefix", split_isolation="unknown", split_region=selected,
                              split_slot="unrecognized", other=999)
            return "symbol_joined"

        with (patch("portal.replay_frame.Memory", return_value=memory),
              patch("portal.result_return._split_rejection", side_effect=rejected)):
            self.assertEqual(_split_status(None, self.unknown),
                             dict(split_current_only="matched", split_guard_current_only="pre_symbol_joined",
                                  split_mark="prefix", split_isolation="unknown"))
        point = anchor[1]
        wide = dict(anchor[0])
        choices = [(wide, point, "menu"), (*anchor, "menu")]
        with (patch("portal.settlement._result_matches", return_value=(choices, {point})),
              patch("portal.settlement.bounds", side_effect=lambda edge, _: (
                  (490, 915, 840, 963) if edge is wide else (628, 915, 841, 963)))):
            self.assertEqual(split_candidate(memory, self.unknown), (None, "crossing_with_same_point_alternative"))
            self.assertIsNone(split_next(memory, self.unknown))
            choices.pop()
            self.assertEqual(split_candidate(memory, self.unknown), (None, "crossing_only"))

    def test_split_requires_one_current_unborrowed_next_to_menu(self):
        from django.utils import timezone

        memory, key, anchor, decision = self.split_fixture()
        self.assertIsNone(split_next(memory, np.roll(self.unknown, -130, axis=1)))
        with patch("portal.vmos_panels.seen", return_value=True):
            self.assertIsNone(split_next(memory, self.unknown))
        with patch.dict(memory.borrowed, {key: 1}), patch.object(memory, "signature", b"role"):
            self.assertIsNone(split_next(memory, self.unknown))
        with patch.object(memory, "signature", b""):
            self.assertIsNone(split_next(memory, self.unknown))
        with patch.object(memory.history[key], "streak", 1):
            self.assertIsNone(split_next(memory, self.unknown))
        with patch.object(memory.history[key], "expires_at", timezone.now()):
            self.assertIsNone(split_tap_point(memory, anchor, self.unknown, self.unknown, decision))
        memory.edges[key]["target"] = "再挑戦"
        self.assertIsNone(split_next(memory, self.unknown))

    def test_split_rejects_conflicting_semantics_wrong_row_or_wrong_half(self):
        memory, _, anchor, tap = self.split_fixture()
        for changes in (dict(choice="stop"), dict(shared=True), dict(state="results"), dict(intent="retry"),
                        dict(level_progress=False), dict(target="再挑戦"), dict(gain_box=tap.target_box),
                        dict(win_box=tap.retry_box), dict(points=(235, 940)), dict(retry_box=()),
                        dict(retry_box=(500, 919, 600, 960)), dict(retry_box=(120, 840, 380, 900)),
                        dict(retry_box=(120, 919, 640, 960)), dict(target_box=(739, 919, 860, 960)),
                        dict(target_box=(610, 919, 950, 960), points=(890, 940))):
            with self.subTest(changes=changes):
                self.assertIsNone(split_tap_point(memory, anchor, self.unknown, self.unknown, replace(tap, **changes)))

    def test_split_rechecks_background_next_and_unique_retry_on_every_frame(self):
        memory, _, anchor, tap = self.split_fixture()
        for region in ((200, 260, 50, 220), (1103, 1152, 59, 194), (1103, 1152, 329, 464)):
            top, bottom, left, right = region
            changed = self.unknown.copy()
            changed[top:bottom, left:right] = 0
            self.assertIsNone(split_tap_point(memory, anchor, self.unknown, changed, tap))
        for left in (59, 329):
            duplicate = self.unknown.copy()
            duplicate[720:769, left:left+135] = duplicate[1103:1152, left:left+135]
            self.assertIsNone(split_tap_point(memory, anchor, duplicate, duplicate, tap))

    def test_split_rejects_late_overlay_inside_the_reviewed_view_only(self):
        memory, _, anchor, tap = self.split_fixture()
        changed = self.unknown.copy()
        changed[72:96, 210:330] = 0
        changed[1176:, 210:330] = 0
        self.assertEqual(split_tap_point(memory, anchor, self.unknown, changed, tap), anchor[1])
        changed[96:120, 210:330] = 0
        self.assertEqual(split_next(memory, changed)[1], anchor[1])
        self.assertIsNone(split_tap_point(memory, anchor, self.unknown, changed, tap))

    def test_intermediate_next_cannot_supply_the_anchor_or_change_the_shared_points(self):
        from .settlement import next_consensus
        route, key, tap = self.alternate_fixture()
        edge = route.memory.edges[key]
        via = (edge, (740, 940), "#" + "a"*23)
        direct = (edge, tap.points, "menu")
        self.assertIsNone(next_consensus([via], {via[1]})[0])
        self.assertIsNone(next_consensus([via, direct], {via[1]})[0])
        self.assertIsNone(next_consensus([via, (edge, (735, 800), "menu")], {via[1], (735, 800)})[0])
        for dest in ("#" + "A"*23, "#" + "a"*22, "#" + "a"*24, "battle"):
            self.assertEqual(next_consensus([direct, (edge, tap.points, dest)], {tap.points}),
                             (None, "other_destination"))

    def teach_alternate(self):
        from .settlement import confirm_neutral_next

        route, _, tap = self.alternate_fixture()
        session = route.menu_session
        session.single_battle = True
        tap = replace(tap, state="results_with_retry")
        with patch("drapo.vision_agent.recover", return_value=tap) as model:
            self.assertIs(self.read(route, self.unknown, 1), tap)
        self.assertIn(tap.state, model.call_args.kwargs["goal"])
        self.assertIs(session.live_tap(tap, self.unknown), tap)
        key, local, row = session.alternate_teacher
        self.assertNotIn(key, route.memory.confirmed)
        self.assertFalse(key[0].startswith("g:"))
        log = Mock()
        confirm_neutral_next(route.memory, log, key, "model", session.vector, row=row)
        log.record_reuse.assert_called_once_with(route.memory, key, "model_verified", "tap")
        route.memory.flush()
        self.enterContext(patch.object(Memory, "recommend", return_value=None))
        return key, local

    def test_alternate_teacher_requires_positive_retry_evidence_without_blocking_the_model(self):
        route, _, tap = self.alternate_fixture()
        session = route.menu_session
        route.identity = SimpleNamespace(owns=lambda image: True)
        blank = self.unknown.copy()
        blank[1100:1147, :270] = 0
        for i, (image, single) in enumerate(((self.unknown, False), (blank, True), (self.unknown, True)), 1):
            session.single_battle = single
            with patch("drapo.vision_agent.recover", return_value=tap):
                self.assertIs(self.read(route, image, i), tap)
            self.assertEqual(bool(session.alternate_teacher), single and image is self.unknown)
            self.assertIs(session.live_tap(tap, image), tap)
            self.assertIsNone(session.alternate_teacher)

    def test_private_alternate_teacher_survives_reload_and_only_acknowledges_neutral(self):
        from .settlement import confirm_neutral_next

        key, local = self.teach_alternate()
        route = self.route()
        route.identity = SimpleNamespace(owns=lambda image: True)
        session = route.menu_session
        session.single_battle = True
        with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")):
            decision = self.read(route, self.unknown, 1)
        self.assertEqual(decision, local)
        self.assertIs(decision, session.learned)
        self.assertIsNone(session.replay)
        self.assertEqual(session.accept(replace(decision)).choice, "stop")
        session.replay = key
        self.assertEqual(session.accept(decision).choice, "stop")
        session.replay = None
        self.assertIs(session.live_tap(session.accept(decision), self.unknown), decision)
        self.assertEqual(session.result_tap, "neutral")
        session.acknowledge(decision)
        self.assertTrue(session.neutral_return)
        self.assertFalse(session.win_confirmed)
        self.assertIsNone(session.pending.replay)
        self.assertIsNone(session.alternate_teacher)
        log = Mock()
        confirm_neutral_next(route.memory, log, key, "local", session.vector)
        log.record_reuse.assert_called_once_with(route.memory, key, "replay_verified", "tap")
        self.assertFalse(route.memory.changes)
        self.tenant.signature = b"other"
        self.assertNotIn(key, self.route().memory.confirmed)

    def test_alternate_replay_checks_saved_control_row_and_each_menu_segment_twice(self):
        key, local = self.teach_alternate()
        other = self.unknown.copy()
        other[1100:1147, :270] = self.menu[1100:1147, :270]
        page = self.unknown.copy()
        page[680:890] = 0
        for image in (other, page):
            for fresh in (False, True):
                route = self.route()
                route.identity = SimpleNamespace(owns=lambda image: True)
                session = route.menu_session
                session.single_battle = True
                if fresh:
                    with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")):
                        decision = self.read(route, self.unknown, 1)
                    self.assertEqual(decision, local)
                    self.assertIsNone(session.live_tap(decision, image))
                    self.assertTrue(session.alternate_attempted)
                with patch("drapo.vision_agent.recover", return_value=local) as model:
                    self.read(route, self.unknown if fresh else image, 2)
                    model.assert_called_once()
                self.assertNotIn(key, route.memory.changes)

    def test_alternate_rechecks_role_and_verified_memory_before_input(self):
        key, _ = self.teach_alternate()
        for change in ("role", "borrowed", "streak", "vector", "replay"):
            route = self.route()
            route.identity = SimpleNamespace(owns=lambda image: True)
            session, memory = route.menu_session, route.memory
            session.single_battle = True
            with patch("drapo.vision_agent.recover", side_effect=AssertionError("model")):
                decision = self.read(route, self.unknown, 1)
            if change == "role":
                memory.signature = b"other"
            elif change == "borrowed":
                memory.borrowed[key] = 1
            elif change == "streak":
                memory.history[key].streak = 1
            elif change == "vector":
                memory.confirmed[key] = bytes(256) + session.vector[256:]
            else:
                session.replay = key
            self.assertIsNone(session.live_tap(decision, self.unknown))

    def test_same_free_next_can_move_but_never_proves_a_win(self):
        from .settlement import alternate_next
        route, key, tap = self.alternate_fixture()
        session = route.menu_session
        old = self.unknown.copy()
        old[1103:1152, 194:329] = old[1103:1152, 329:464]
        self.assertIsNone(alternate_next(route.memory, old))
        old[1103:1152, 329:464] = 0
        self.assertLess(alternate_next(route.memory, old)[1][0], tap.points[0])
        with patch("drapo.vision_agent.recover", return_value=tap) as model:
            self.assertEqual(self.read(route, self.unknown, 1), tap)
        self.assertIn("separate retry", model.call_args.kwargs["goal"])
        self.assertIs(session.alternate_next[0], route.memory.edges[key])
        self.assertEqual(session.live_tap(tap, self.unknown), tap)
        self.assertIsNone(session.live_tap(tap, old))
        self.assertEqual(session.live_tap(tap, self.unknown), tap)
        session.acknowledge(tap)
        self.assertTrue(session.neutral_return)
        self.assertFalse(session.win_confirmed)
        self.assertIsNone(session.pending.replay)
        self.assertIsNone(session.alternate_next)
        session.progress()
        self.assertFalse(session.neutral_return)

    def test_alternate_next_refuses_wrong_control_stale_frame_and_unverified_memory(self):
        from django.utils import timezone
        from .settlement import alternate_next
        route, key, tap = self.alternate_fixture()
        session, memory = route.menu_session, route.memory
        with patch("drapo.vision_agent.recover", return_value=tap):
            self.assertEqual(self.read(route, self.unknown, 1), tap)
        for wrong in (replace(tap, target="もう一度遊ぶ"), replace(tap, win_box=self.tap.win_box)):
            self.assertEqual(session.accept(wrong).choice, "stop")
        for wrong in (replace(tap, points=(250, 940), target_box=(120, 919, 380, 960)),
                      replace(tap, target_box=(110, 919, 860, 960))):
            self.assertIsNone(session.live_tap(session.accept(wrong), self.unknown))
            self.assertEqual(session.live_tap(session.accept(tap), self.unknown), tap)
        hidden = self.unknown.copy()
        hidden[1110:1140, 355:421] = 0
        self.assertIsNone(session.live_tap(tap, hidden))
        self.assertEqual(session.live_tap(tap, self.unknown), tap)
        session.clock = lambda: 100.
        self.assertIsNone(session.live_tap(tap, self.unknown))
        memory.history[key].streak = 1
        self.assertIsNone(alternate_next(memory, self.unknown))
        memory.history[key].streak = 0
        memory.borrowed[key] = 1
        self.assertIsNone(alternate_next(memory, self.unknown))
        memory.borrowed.clear()
        memory.history[key].expires_at = timezone.now()
        self.assertIsNone(alternate_next(memory, self.unknown))
        memory.history[key].expires_at = None
        for label, dest in (("再挑戦", "menu"), ("次へ", "battle")):
            other = (key[0], "conflict", "tap", dest)
            memory._store_edge(other, dict(memory.edges[key], target=label))
            memory._record(other, b"", None)
            self.assertIsNone(alternate_next(memory, self.unknown))
            del memory.edges[other]
