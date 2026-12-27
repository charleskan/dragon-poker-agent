from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv
from django.test import TestCase
from django.utils import timezone

from . import test_semantic_memory as fixture
from .models import VisualTransition
from .replay_frame import replay_frame
from .visual_memory import Memory
from .vmos_route import V08Route


class EntryTransfer(TestCase):
    setUp = fixture.SemanticMemory.setUp
    route = fixture.SemanticMemory.route
    demonstrate = fixture.SemanticMemory.demonstrate

    def teach(self, name, shared=True, end="$event"):
        opening = replace(self.tap, state="page " + name, target="button " + name, shared=shared)
        target = replace(self.tap, state="list " + name, target=end)
        self.demonstrate(name, [(fixture.menu("OPEN"), opening), (fixture.menu(name), target)])

    def test_independent_event_prefixes_agree_without_same_descriptions_or_new_training(self):
        self.teach("A")
        self.teach("B")
        route = self.route("C")
        session = route.menu_session
        page = fixture.menu("OPEN")
        with patch("drapo.vision_agent.recover", side_effect=AssertionError), self.assertNumQueries(0):
            action = fixture.read(route, page)
            self.assertEqual(action.points, (500, 300))
            self.assertIsNone(session.live_tap(action, fixture.menu("CLOSED")))
            with patch("portal.entry.match_target", side_effect=[(action.points, ""), (None, "target_missing")]):
                self.assertIsNone(session.live_tap(action, page))
            self.assertEqual(session.live_tap(action, page).points, action.points)
            session.acknowledge(action)
            self.assertEqual(route.memory.counts["transfer_replays"], 1)
            self.assertNotIn("transfer_success", route.memory.counts)
            session.observed("battle")
            self.assertEqual(route.memory.counts["transfer_success"], 1)
        self.assertFalse(route.memory.changes)
        job = SimpleNamespace(tenant=self.a, created=timezone.now(), detail={})
        raw = cv.imencode(".jpg", page)[1].tobytes()
        previous = [(12, raw), (11, cv.imencode(".jpg", fixture.menu("CLOSED"))[1].tobytes()), (10, b"")]
        result = replay_frame(job, route.quest, raw, previous=previous)
        self.assertTrue(result["shared"]["transfer"]["prior_transfer"])
        same, other = result["shared"]["transfer"]["prior_views"]
        self.assertTrue(same["exact"] and same["unchanged"] and same["same_point"])
        self.assertEqual(other["incident_id"], 11)
        self.assertFalse(other["exact"] or other["unchanged"] or other["target_present"])
        VisualTransition.objects.filter(knowledge__target="button B").update(verified=timezone.now())
        result = replay_frame(job, route.quest, cv.imencode(".jpg", page)[1].tobytes())
        self.assertFalse(result["shared"]["transfer"]["prior_transfer"])

    def test_no_transfer_after_selection_or_to_normal_quests_or_same_event_variants(self):
        self.teach("A")
        self.teach("B")
        image = fixture.menu("OPEN")
        shared = V08Route.shared_key
        route = self.route("C")
        with patch("drapo.vision_agent.recover", return_value=replace(self.tap, target="$event")) as model:
            route.menu_session.acknowledge(fixture.read(route, fixture.menu("CHOOSE")))
            fixture.read(route, image, 2)
            self.assertEqual(model.call_count, 2)
        self.assertFalse(Memory(self.a, {}, replace(self.quest, until=None), goals=V08Route.goals({})).entries)
        self.assertFalse(self.route("C", tenant=self.b).memory.entries)
        self.assertIsNone(self.route("B", "next").memory.recommend(shared, image, screen=image))

    def test_no_transfer_from_private_or_unconnected_or_parameter_controls(self):
        self.teach("A")
        self.teach("B", shared=False)
        self.teach("D", end="$difficulty")
        page = fixture.menu("OPEN")
        self.assertIsNone(self.route("C").memory.recommend(V08Route.shared_key, page, screen=page))

    def test_conflicting_votes_abstain(self):
        self.teach("A")
        self.teach("B")
        route = self.route("C")
        page = fixture.menu("OPEN")
        from .entry import entry_tap
        with patch("portal.entry.match_target", side_effect=[((500, 300), ""), ((500, 700), "")]):
            self.assertIsNone(entry_tap(route.memory.entries, next(iter(route.memory.entries.values()))[0], page))

    def test_scan_inspection_only_sees_prior_common_entrances_to_special_dungeons(self):
        from drapo.quests import CATALOGUE
        from .entry import entry_tap
        from .replay_frame import scan_probe
        from .visual_memory import menu_vector, scan_entries

        self.teach("A")
        special = self.quest
        self.quest = CATALOGUE["green"]
        self.teach(self.quest.jp)
        self.quest = special
        cutoff = timezone.now()
        self.teach("B")
        page = fixture.menu("OPEN")
        entries = scan_entries(self.a, "42")
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(key[0] == "entry" for key in entries))
        self.assertEqual(entry_tap(entries, menu_vector(page), page)[3], (500, 300))
        self.assertEqual(scan_probe(entries, page), {"scan_x": 500, "scan_y": 300})
        prior = scan_entries(self.a, "42", verified_before=cutoff)
        self.assertEqual(len(prior), 1)
        self.assertIsNone(entry_tap(prior, menu_vector(page), page))
        counters = scan_probe(prior, page, inspect_miss=True)
        self.assertEqual((counters["scan_sources"], counters["scan_aligned"], counters["scan_unique"]), (1, 1, 1))
        self.assertNotIn("scan_unique_point", counters)
        changed = page.copy()
        changed[660:850, 50:510] = 155
        shadow = scan_probe(entries, changed, inspect_miss=True)
        self.assertEqual(shadow["scan_unique_point"], (500, 300))
        self.assertNotIn("scan_x", shadow)
        self.assertNotIn("scan_three_point", shadow)
        self.assertEqual(scan_probe({}, page, inspect_miss=True)["scan_sources"], 0)
        self.assertFalse(scan_entries(self.b, "42"))
        self.assertFalse(scan_entries(self.a, "43"))

    def test_scroll_revisit_requires_a_newly_visible_verified_entrance(self):
        from .menu_session import Observation, Step
        from .visual_memory import menu_vector
        page = fixture.menu("OPEN")
        for y in (175, 460, 740, 1010):
            page[y:y+8, 40:300] = 95
        for name in ("A", "B"):
            self.demonstrate(name, [(page, replace(self.tap, target="zone " + name)),
                                    (fixture.menu(name), replace(self.tap, target="$event"))])
        for earlier, preceding, visible, allowed in (
                ("swipe", "swipe", False, True), ("tap", "swipe", False, False),
                ("swipe", "tap", False, False), ("swipe", "swipe", True, False)):
            route = self.route("C")
            session = route.menu_session
            previous = fixture.menu("CLOSED")
            if visible:
                previous = page.copy()
                previous[700:820] = 160
            session.before = Observation(previous, 2, 2, 2)
            session.pending = Step(route.shared_key, preceding, menu_vector(previous))
            session.completed = [(Step(route.shared_key, earlier, menu_vector(page)), menu_vector(previous))]
            with patch("drapo.vision_agent.recover", return_value=self.tap) as model:
                decision = fixture.read(route, page, 3)
                self.assertEqual(not model.called, allowed)
                if allowed:
                    self.assertEqual(session.replay[0], "entry")
                    self.assertEqual(session.live_tap(decision, page).points, (500, 300))
                    self.assertIsNone(session.live_tap(decision, previous))

    def test_normal_dungeons_cannot_vote_for_special_event_taps_or_the_reverse(self):
        from drapo.quests import CATALOGUE
        special = self.quest
        self.teach("A")
        self.quest = CATALOGUE["green"]
        self.teach(self.quest.jp)
        self.quest = special
        menu = fixture.menu("OPEN")
        route = self.route("B")
        self.assertEqual(len(route.memory.entries), 1)
        self.assertIsNone(route.memory.recommend(V08Route.shared_key, menu, screen=menu))
        self.teach("B")
        route = self.route("C")
        self.assertEqual(len(route.memory.entries), 2)
        normal = Memory(self.a, {}, CATALOGUE["blue"], goals=V08Route.goals({}))
        self.assertFalse(normal.general)
        self.assertFalse(normal.entries)

    def test_only_direct_same_event_entrance_to_a_different_tier_is_a_candidate(self):
        page = fixture.menu("LIST")
        self.demonstrate("A", [(page, replace(self.tap, target="$event")), (fixture.menu("ONI"), self.tap)])
        job = SimpleNamespace(tenant=self.a, created=timezone.now(), detail={})
        raw = cv.imencode(".jpg", page)[1].tobytes()
        for target, expected in [(replace(self.quest, difficulty="another"), True),
                                 (replace(self.quest, jp="Other", difficulty="another"), False),
                                 (replace(self.quest, until=None, vmos_event=True, difficulty="another"), False),
                                 (self.quest, False)]:
            info = replay_frame(job, target, raw)["shared"]["transfer"]
            self.assertEqual(info["sibling_match"], expected)
            self.assertEqual(info["sibling_links"], int(expected))

    def test_two_verified_normal_routes_can_share_only_the_region_entrance(self):
        from drapo.quests import CATALOGUE
        from .targets import describe
        from .visual_memory import menu_vector
        region = fixture.menu("REGION")
        listing = fixture.menu("NORMAL")
        shared = V08Route.shared_key
        goals = V08Route.goals({})
        for name in ("green", "blue"):
            quest = CATALOGUE[name]
            memory = Memory(self.a, {}, quest, goals=goals)
            edge = describe(replace(self.tap, target="region " + name), region)
            memory.learn(shared, region, "tap", "battle", after=menu_vector(listing), points=self.tap.points, edge=edge)
            row = describe(replace(self.tap, target="$event"), listing)
            memory.learn(shared, listing, "tap", "battle", points=self.tap.points, edge=row)
            memory.flush()
        target = CATALOGUE["red"]
        memory = Memory(self.a, {}, target, goals=goals)
        self.assertEqual(len(memory.entries), 2)
        step = memory.recommend(shared, region, screen=region)
        self.assertEqual(step[-1][0], "entry")
        self.assertIsNone(memory.recommend(shared, listing, screen=listing))
        self.assertIsNone(memory.recommend(shared, region, screen=region, opening=False))
        for other in (replace(target, jp="unknown"), replace(target, difficulty="other"),
                      replace(target, key="unknown"), replace(target, vmos_event=True)):
            self.assertFalse(Memory(self.a, {}, other, goals=goals).entries)

    def test_borrowed_event_tap_cannot_choose_the_previous_difficulty_or_teach_itself(self):
        page = fixture.menu("LIST")
        tiers = fixture.menu("ONI")
        self.demonstrate("A", [(page, replace(self.tap, target="$event")), (tiers, self.tap)])
        route = self.route("A", "another")
        session = route.menu_session
        with patch("drapo.vision_agent.recover", return_value=self.tap) as model:
            action = fixture.read(route, page)
            model.assert_not_called()
            self.assertIsNone(session.live_tap(action, tiers))
            session.acknowledge(session.live_tap(action, page))
            self.assertFalse(session.opening)
            self.assertEqual(route.memory.counts["same_event_replays"], 1)
            fixture.read(route, tiers, 2)
            model.assert_called_once()
            session.observed("battle")
        self.assertFalse(route.memory.changes)
        self.assertEqual(route.memory.counts["same_event_success"], 1)
        self.assertNotIn("transfer_success", route.memory.counts)

    def test_old_difficulty_prefix_needs_an_independent_event_and_does_not_replace_its_entrance(self):
        page, listing = fixture.menu("OPEN"), fixture.menu("LIST")
        self.demonstrate("A", [(page, replace(self.tap, target="Open")), (listing, replace(self.tap, target="$event")),
                               (fixture.menu("TIER"), self.tap)])
        self.assertIsNone(self.route("A", "new").memory.recommend(V08Route.shared_key, page, screen=page))
        self.teach("B")
        route = self.route("A", "new")
        session = route.menu_session
        with patch("drapo.vision_agent.recover", side_effect=AssertionError):
            action = fixture.read(route, page)
            self.assertEqual(session.replay[0], "related")
            session.acknowledge(session.live_tap(action, page))
            self.assertTrue(session.opening)
            target = fixture.read(route, listing, 2)
            self.assertEqual(session.replay[0], "sibling")
            session.acknowledge(session.live_tap(target, listing))
            self.assertFalse(session.opening)
        self.assertEqual(route.memory.counts["same_event_replays"], 2)
        self.assertNotIn("transfer_replays", route.memory.counts)
