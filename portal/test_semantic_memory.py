from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np
from django.test import TestCase
from django.utils import timezone

from drapo.quests import Quest
from drapo.vision_agent import RecoveryDecision
from .models import Knowledge, Tenant
from .scan_cache import fingerprint
from .visual_memory import Memory
from .vmos_route import V08Route


def menu(label, y=300):
    image = np.zeros((1200, 540, 3), np.uint8)
    cv.putText(image, label, (130, round(y*1.2)+15), cv.FONT_HERSHEY_SIMPLEX, 1.6, (255,)*3, 3)
    return image


def read(route, image, seq=1):
    return route.request(SimpleNamespace(image=image, number=seq, captured=seq), False, 30)()


class SemanticMemory(TestCase):
    def setUp(self):
        self.a, self.b = (Tenant.objects.create(name=n, signature=n.encode(), provider="vmos",
                                                handover={"vmos": {"installed_code": 42}}) for n in "AB")
        self.quest = Quest("a", "A", "A", 1, 12, "鬼級", timezone.now()+timedelta(days=1))
        self.tap = RecoveryDecision("tap", None, None, None, points=(500, 300), shared=True,
                                    target_box=(200, 250, 800, 350), target="$difficulty",
                                    state="tiers", intent="choose difficulty")

    def route(self, event, difficulty="鬼級", tenant=None, deck=1, sp=2):
        q = replace(self.quest, jp=event, difficulty=difficulty)
        groups = dict(deckGroup=deck, spGroup=sp)
        memory = Memory(tenant or self.a, {}, q, goals=V08Route.goals(groups))
        route = V08Route(memory, None, q)
        route.menu_session.clock = lambda: 6.
        route.loadout = groups
        return route

    def demonstrate(self, event, steps):
        route = self.route(event)
        for seq, (image, tap) in enumerate(steps, 1):
            with patch("drapo.vision_agent.recover", return_value=tap) as model:
                route.menu_session.acknowledge(read(route, image, seq))
                model.assert_called_once()
        route.menu_session.observed("battle")
        route.memory.flush()

    def test_tier_rule_records_only_the_delivered_selection_at_battle(self):
        route = self.route("A")
        route.screen_log = Mock(trace_selection=True, round="1")
        session = route.menu_session
        rule = dict(key="a" * 32, ref=55, points=self.tap.points, table_match=True)
        frame = SimpleNamespace(image=menu("TIER"), number=2, captured=5)
        with (patch("portal.tier_rule.propose", return_value=rule),
              patch("portal.tier_rule.recheck", return_value=True),
              patch("drapo.vision_agent.recover", side_effect=AssertionError("model"))):
            tap = session.live_tap(session.accept(read(route, menu("TIER"))), frame.image)
            session.acknowledge(tap)
            session.note_selection(tap, frame, dict(x=540, y=720), 3)
        route.screen_log.record_selections.assert_not_called()
        session.observed("battle")
        (tags, receipt, image, _), = route.screen_log.record_selections.call_args.args[0]
        self.assertEqual(tags, ("$difficulty",))
        self.assertEqual(receipt, dict(source="rule", source_key=rule["key"], reference_id=55,
                                       seq=3, frame=2, x=270, y=360))
        self.assertIs(image, frame.image)
        route.screen_log.record_reuse.assert_not_called()
        self.assertFalse(route.memory.changes)
        self.assertNotIn("replayed", route.memory.counts)
        self.assertEqual(route.memory.counts["tier_sent"], 1)
        self.assertEqual(route.memory.counts["tier_table_match"], 1)

    def test_tier_rule_rejection_returns_to_model_without_a_second_attempt(self):
        route = self.route("A")
        route.screen_log = Mock(trace_selection=True, round="1")
        session = route.menu_session
        rule = dict(key="a" * 32, ref=55, points=self.tap.points)
        with (patch("portal.tier_rule.propose", return_value=rule) as propose,
              patch("portal.tier_rule.recheck", return_value=False) as recheck,
              patch("drapo.vision_agent.recover", return_value=self.tap) as model):
            tap = session.accept(read(route, menu("TIER")))
            self.assertIsNone(session.live_tap(tap, menu("CHANGED")))
            self.assertIsNone(session.live_tap(tap, menu("TIER")))
            session.discard_frames()
            for seq in (2, 3):
                self.assertEqual(read(route, menu("TIER"), seq), self.tap)
        propose.assert_called_once()
        recheck.assert_called_once()
        self.assertEqual(route.memory.counts["tier_stale"], 1)
        self.assertEqual(route.memory.counts["tier_reject_error"], 1)
        self.assertEqual(model.call_count, 2)
        self.assertFalse(route.memory.changes)

    def test_tier_rejection_counts_one_reason_and_only_body_stability(self):
        for reason in ("precondition", "deadline", "role", "badges", "focus", "body", "auth", "error"):
            route = self.route("A")
            route.screen_log = Mock(trace_selection=True, round="1")
            session = route.menu_session
            rule = dict(key="a" * 32, ref=55, points=self.tap.points, rejection=reason,
                        stable_list=True, stable_preview=True)
            with (self.subTest(reason=reason), patch("portal.tier_rule.propose", return_value=rule),
                  patch("portal.tier_rule.recheck", return_value=False) as recheck):
                tap = session.accept(read(route, menu("TIER")))
                if reason == "precondition":
                    route.screen_log.trace_selection = False
                if reason == "deadline":
                    session.clock = lambda: 25.
                self.assertIsNone(session.live_tap(tap, menu("TIER")))
                self.assertEqual(recheck.called, reason not in ("precondition", "deadline"))
                expected = {"tier_stale": 1, "tier_reject_" + reason: 1}
                if reason == "body":
                    expected.update(tier_stable_list=1, tier_stable_preview=1)
                self.assertEqual({k: v for k, v in route.memory.counts.items() if k.startswith("tier_")}, expected)

    def test_tier_rule_skips_normal_jobs_ambiguity_and_direct_replay(self):
        page = menu("TIER")
        with patch("portal.tier_rule.propose", side_effect=AssertionError("tier rule")):
            self.demonstrate("A", [(page, self.tap)])
            route = self.route("A")
            route.screen_log = Mock(trace_selection=True, round="1")
            self.assertEqual(read(route, page).points, self.tap.points)
            self.assertEqual(route.menu_session.review_source, "local")
            with (patch.object(route.memory, "recommend", return_value=None),
                  patch("drapo.vision_agent.recover", return_value=self.tap) as model):
                route.memory.last_miss = "ambiguous"
                read(route, menu("OTHER"), 2)
                model.assert_called_once()

    def test_preview_retrieval_requires_unique_original_control(self):
        page = menu("OPEN")
        self.demonstrate("A", [(page, replace(self.tap, target="Open"))])
        route = self.route("A")
        session = route.menu_session
        session.memory = route.memory
        replay = session._replay_preview
        self.assertEqual(replay(route.shared_key, page, page)[3], self.tap.points)
        self.assertIsNone(replay(route.shared_key, page, menu("OTHER")))
        self.assertIsNone(replay(route.shared_key, page, np.maximum(page, menu("OPEN", 600))))
        self.demonstrate("B", [(page, self.tap)])
        session.memory = self.route("B").memory
        self.assertIsNone(replay(route.shared_key, page, page))

    def test_two_independent_events_teach_relocation_but_do_not_substitute_parameters(self):
        for event in "AB":
            first = replace(self.tap, state="events", intent="open", target="$event")
            self.demonstrate(event, [(menu(event), first), (menu("ONI"), self.tap)])
        self.assertEqual(Knowledge.objects.filter(subject="events", object="tiers").count(), 2)
        route = self.route("C", tenant=self.b)
        with patch("drapo.vision_agent.recover") as model, self.assertNumQueries(0):
            action = read(route, menu("ONI", 600))
            model.assert_not_called()
            self.assertEqual(action.points, (500, 600))
            self.assertEqual(route.menu_session.live_tap(action, menu("ONI", 400)).points, (500, 400))
            self.assertIsNone(route.menu_session.live_tap(action, menu("OTHER", 600)))
            route.menu_session.acknowledge(action)
            route.menu_session.observed("battle")
        route.memory.flush()
        self.assertEqual(Knowledge.objects.filter(subject="tiers").values("example").distinct().count(), 2)
        for difficulty, label in (("鬼級", "A"), ("鬼級", "B"), ("竜級", "ONI")):
            other = self.route("C", difficulty)
            with patch("drapo.vision_agent.recover") as model:
                read(other, menu(label))
                model.assert_called_once()
                self.assertIn("events -> open $event -> tiers", other.menu_session.hint)

    def test_new_event_reuses_either_verified_style_and_defers_conflicts(self):
        self.demonstrate("A", [(menu("ONI"), self.tap)])
        self.demonstrate("B", [(menu("XXXXX"), self.tap)])
        both = np.maximum(menu("ONI", 550), menu("XXXXX", 770))
        for label, y in (("ONI", 550), ("XXXXX", 770)):
            route = self.route("C", tenant=self.b)
            with patch("drapo.vision_agent.recover") as model, self.assertNumQueries(0):
                action = read(route, menu(label, y))
                model.assert_not_called()
                self.assertEqual(action.points, (500, y))
                self.assertIsNone(route.menu_session.live_tap(action, both))
        for view in (both, menu("UNKNOWN"), np.maximum(menu("ONI", 450), menu("ONI", 650))):
            with patch("drapo.vision_agent.recover") as model:
                read(self.route("D", tenant=self.b), view)
                model.assert_called_once()

    def test_repeated_event_view_does_not_evict_a_distinct_demonstration(self):
        routes = [self.route(event) for event in "ABC"]
        for route, label in zip(routes, ("ONI", "XXXXX", "XXXXX")):
            with patch("drapo.vision_agent.recover", return_value=self.tap) as model:
                route.menu_session.acknowledge(read(route, menu(label)))
                model.assert_called_once()
            route.menu_session.observed("battle")
            route.memory.flush()
        old = menu("ONI", 700)
        new = menu("XXXXX", 450)
        for view, y in ((old, 700), (new, 450)):
            route = self.route("D", tenant=self.b)
            self.assertEqual(len(route.memory.cache), 2)
            with patch("drapo.vision_agent.recover") as model:
                action = read(route, view)
                model.assert_not_called()
                self.assertEqual(action.points, (500, y))
        with patch("drapo.vision_agent.recover") as model:
            read(self.route("D", tenant=self.b), np.maximum(old, new))
            model.assert_called_once()

    def test_parameterized_tap_does_not_become_global_results_memory(self):
        route = self.route("A")
        frame = SimpleNamespace(image=menu("GROUP"), number=1, captured=1)
        with patch("drapo.vision_agent.recover", return_value=replace(self.tap, target="$deck")):
            route.menu_session.acknowledge(route.request(frame, True, 30)())
        route.menu_session.observed("menu")
        route.memory.flush()
        self.assertFalse(self.a.transitions.exists())

    def test_personal_labels_are_bound_to_account_and_requested_groups(self):
        for target, event in (("$deck", "A"), ("$sp", "B")):
            self.demonstrate(event, [(menu("GROUP"), replace(self.tap, target=target))])
            with patch("drapo.vision_agent.recover") as model:
                self.assertEqual(read(self.route(event), menu("GROUP", 600)).points, (500, 600))
                model.assert_not_called()
                for other in (self.route(event, tenant=self.b), self.route(event, deck=2), self.route(event, sp=3)):
                    read(other, menu("GROUP"))
                self.assertEqual(model.call_count, 3)
        self.assertFalse(Knowledge.objects.filter(transition__scope__startswith="g:").exists())

    def test_exploration_reuses_public_route_but_rereads_the_catalogue(self):
        from .menu_session import MenuSession

        session = MenuSession(clock=lambda: 10.)
        memory = Memory(self.a, {}, self.quest)
        first = replace(self.tap, state="lobby", intent="browse", target="MENU")
        second = replace(self.tap, state="selection", intent="open", target="SPECIAL")
        report = RecoveryDecision("record_event", None, None, None)

        def observe(label, seq, known=True):
            session.read(menu(label), seq=seq, at=seq, memory=memory, phase="events",
                         goal=f"Scan at {seq}", options={}, catalogue_screen=fingerprint(menu(label)),
                         catalogue_known=known)
            return session.review()

        with patch("drapo.vision_agent.recover", side_effect=[first, second, report]) as model:
            session.acknowledge(observe("MENU", 1))
            session.acknowledge(observe("SPECIAL", 2))
            observe("NEW", 3)
            self.assertTrue(session.observed("event_list"))
            self.assertEqual(model.call_count, 3)
        memory.flush()
        self.assertTrue(Knowledge.objects.filter(subject="lobby", object="selection").exists())
        memory = Memory(self.b, {})
        session.reset()
        with patch("drapo.vision_agent.recover", return_value=report) as model:
            decision = observe("MENU", 1)
            self.assertIsNone(session.ground(decision, menu("MENU", 500), seq=2, at=2))
            self.assertIsNone(session.ground(decision, menu("CHANGED"), seq=2, at=2))
            observe("MENU", 3)
            model.assert_called_once()
            session.reset()
            observe("MENU", 1, known=False)
            observe("MENU2", 2)
            self.assertEqual(model.call_count, 3)
            model.reset_mock()
            session.reset()
            for seq, label in enumerate(("MENU", "SPECIAL"), 1):
                decision = observe(label, seq)
                self.assertEqual(decision.points, (500, 300))
                self.assertTrue(session.ground(decision, menu(label), seq=seq+1, at=seq+1))
                session.acknowledge(decision)
            model.assert_not_called()
            observe("NEW", 3)
            session.observed("event_list")
            observe("MENU", 4)
            self.assertEqual(model.call_count, 2)

    def test_catalogue_replays_distinct_visits_and_reviews_only_the_exit(self):
        from .menu_session import MenuSession

        session = MenuSession(clock=lambda: 20.)
        memory = Memory(self.a, {})
        actions = [
            replace(self.tap, target="A"),
            RecoveryDecision("back", None, None, None, shared=True),
            RecoveryDecision("swipe", None, None, None, points=(420, 700, 420, 300), shared=True),
            RecoveryDecision("back", None, None, None, shared=True),
        ]

        def run(known):
            for seq, (label, expected) in enumerate(zip(("LIST", "A", "LIST", "NEXT"), actions), 1):
                image = menu(label)
                if known:
                    image[110:130, 220:355] = 255
                session.read(image, seq=seq, at=seq, memory=memory, phase="events", goal="Scan",
                             options={}, catalogue_screen=fingerprint(image), catalogue_known=known)
                if seq > 1:
                    self.assertTrue(session.observed("difficulty" if label == "A" else "event_list"))
                action = session.review()
                if known:
                    self.assertEqual(session.review_source, "model" if label == "NEXT" else "local")
                self.assertEqual(session.ground(action, image, seq=seq+1, at=seq+1), expected.gesture())
                session.acknowledge(action)
            session.read(menu("HOME"), seq=5, at=5, memory=memory, phase="events",
                         goal="Scan", options={}, catalogue_screen=fingerprint(menu("HOME")))
            self.assertTrue(session.observed("home"))

        with patch("drapo.vision_agent.recover", side_effect=actions) as model:
            run(False)
            self.assertEqual(model.call_count, 4)
        memory.flush()
        memory = Memory(self.b, {})
        session.reset()
        with patch("drapo.vision_agent.recover", return_value=actions[-1]) as model, self.assertNumQueries(0):
            run(True)
            model.assert_called_once()
            self.assertEqual(memory.counts["replay_success"], 3)

    def test_exploration_never_replays_legacy_gestures_without_content_identity(self):
        from .targets import describe

        image = menu("ROW")
        for target in ("$difficulty", "$event", "$deck", "$sp", ""):
            memory = Memory(self.a, {})
            edge = describe(replace(self.tap, target=target), image)
            memory.learn("events", image, "tap", "event_list", points=self.tap.points, edge=edge)
            self.assertIsNone(memory.recommend("events", image, screen=image))
        memory.learn("events", image, "swipe", "event_list", points=(500, 700, 500, 200))
        memory.learn("events", image, "tap", "event_list", points=(100, 200))
        self.assertIsNone(memory.recommend("events", image, screen=image))

    def test_new_job_probes_expected_label_once_per_action_even_during_wait(self):
        self.demonstrate("A", [
            (menu("OPEN"), replace(self.tap, state="home", intent="open", target="OPEN")),
            (menu("ROW"), self.tap),
        ])
        route = self.route("A")
        session = route.menu_session
        counts = route.memory.counts
        with patch("drapo.vision_agent.recover") as model:
            session.acknowledge(read(route, menu("OPEN")))
            self.assertEqual(counts["graph_predictions"], 1)
            session.wait_until = 20
            for y in (200, 400, 600):
                self.assertFalse(session.predict(menu("ANIM", y)))
            self.assertNotIn("graph_hits", counts)
            view = menu("ROW", 700)
            self.assertTrue(session.predict(view))
            session.discard_frames()
            self.assertIsNone(session.predicted)
            self.assertTrue(session.predictions)
            self.assertFalse(session.predict(menu("OTHER")))
            self.assertTrue(session.predict(view))
            with patch.object(route.memory, "recommend", side_effect=AssertionError("duplicate lookup")):
                tap = read(route, view, 2)
            self.assertEqual(tap.points, (500, 700))
            self.assertIsNone(session.live_tap(tap, menu("OTHER")))
            self.assertNotIn("graph_hits", counts)
            tap = session.live_tap(tap, menu("ROW", 600))
            session.acknowledge(tap)
            self.assertEqual(counts["graph_hits"], 1)
            self.assertEqual(counts["graph_predictions"], 1)
            session.observed("battle")
            self.assertEqual(counts["replay_success"], 2)
            self.assertFalse(session.predictions)
            model.assert_not_called()
