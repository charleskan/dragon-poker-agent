from dataclasses import replace
from unittest.mock import patch

import numpy as np
from django.test import TestCase

from drapo.vision_agent import RecoveryDecision
from .models import Tenant
from .targets import describe
from .test_semantic_memory import menu
from .visual_memory import Memory


class GraphReplay(TestCase):
    goal = "loadout:3:2:goal-v2"

    def setUp(self):
        self.tenant = Tenant.objects.create(name="A", signature=b"A", provider="vmos",
                                             handover={"vmos": {"installed_code": 42}})
        self.memory = Memory(self.tenant, {})
        self.tap = RecoveryDecision("tap", None, None, None, points=(500, 300),
                                    target_box=(200, 250, 800, 350), intent="choose")

    def learn(self, subject, target, dest, x=500):
        frame = menu(target)
        tap = replace(self.tap, state=subject, target=target, points=(x, 300))
        edge = dict(describe(tap, frame), object=dest, duration_ms=800)
        self.memory.learn(self.goal, frame, "tap", "battle", points=tap.points, edge=edge)

    def lookup(self, frame, previous=None):
        with self.assertNumQueries(0):
            return self.memory.recommend(self.goal, frame, screen=frame, previous=previous)

    def test_graph_disambiguates_live_labels_before_and_after_refresh(self):
        self.learn("home", "OPEN", "list")
        self.learn("list", "ROW", "detail")
        self.learn("detail", "NEXT", "battle")
        screen = np.maximum(menu("ROW", 550), menu("NEXT", 800))
        for persisted in (False, True):
            if persisted:
                self.memory.flush()
                self.memory.refresh()
            self.assertIsNone(self.lookup(screen))
            self.assertEqual(self.memory.last_miss, "ambiguous")
            previous = dict(subject="home", relation="choose", target="OPEN")
            self.assertEqual(self.lookup(screen, previous)[3], (500, 550))
            self.assertEqual(self.memory.last_miss, "")
            self.assertEqual(self.lookup(screen, dict(object="detail"))[3], (500, 800))
            self.assertEqual(self.lookup(menu("NEXT"), previous)[3], (500, 300))

    def test_matching_source_disambiguates_persistent_control_but_not_same_page_conflicts(self):
        footer = menu("Home", 900)
        page = np.maximum(menu("Open"), footer)
        other = np.maximum(menu("Other"), footer)
        control = replace(self.tap, state="list", target="Open")
        home = replace(control, target="Home", points=(500, 900), target_box=(200, 850, 800, 950))

        def teach(image, tap):
            edge = dict(describe(tap, image), object="detail", duration_ms=800)
            self.memory.learn(self.goal, image, "tap", "battle", points=tap.points, edge=edge)

        teach(page, control)
        teach(other, home)
        self.memory.flush()
        self.memory.refresh()
        for previous in (None, dict(object="list")):
            self.assertEqual(self.lookup(page, previous)[3], control.points)
            self.assertEqual(self.lookup(other, previous)[3], home.points)

        teach(page, home)
        for previous in (None, dict(object="list")):
            self.assertIsNone(self.lookup(page, previous))
            self.assertEqual(self.memory.last_miss, "ambiguous")

    def test_unboxed_taps_cannot_outvote_an_ambiguous_view(self):
        self.learn("list", "OPEN", "detail")
        self.learn("list", "HOME", "home")
        view = np.maximum(menu("OPEN", 550), menu("HOME", 800))
        self.assertIsNone(self.lookup(view))
        self.memory.learn(self.goal, view, "tap", "battle", points=(520, 555))
        self.assertIsNone(self.lookup(view))
        other = self.memory.learn(self.goal, view, "tap", "battle", points=(470, 545))
        self.memory.flush()
        self.memory.refresh()
        self.assertIsNone(self.lookup(view))
        self.assertIsNone(self.lookup(view, dict(object="list")))
        self.memory._contradict(other)
        self.assertIsNone(self.lookup(view))

    def test_popularity_is_not_a_route(self):
        page = np.maximum(menu("Open"), menu("Home", 900))
        for label, y in (("Open", 300), ("Home", 900)):
            tap = replace(self.tap, state="list", target=label, points=(500, y),
                          target_box=(200, y-50, 800, y+50))
            self.memory.learn(self.goal, page, "tap", "battle", points=tap.points, edge=describe(tap, page))
        self.assertIsNone(self.lookup(page))
        extra = self.memory.learn(self.goal, page, "tap", "battle", points=(530, 310))
        self.assertIsNone(self.lookup(page))
        self.memory._contradict(extra)
        self.assertIsNone(self.lookup(page))

    def test_route_ignores_detour_even_when_more_popular(self):
        self.learn("list", "OPEN", "detail")
        self.learn("list", "HOME", "home")
        self.learn("home", "BACK", "list")
        self.learn("detail", "GO", "battle")
        self.memory.flush()
        self.memory.refresh()
        view = np.maximum(menu("OPEN", 550), menu("HOME", 800))
        prev = dict(object="list")
        for k, edge in self.memory.edges.items():
            if edge["target"] == "HOME":
                self.memory.history[k].successes = 100
        self.assertEqual(self.lookup(view, prev)[3], (500, 550))
        prepared = self.memory.predict(self.goal, prev)
        self.assertEqual(self.memory.match_prediction(prepared, view)[3], (500, 550))
        # Invalidate the only path to battle. No coordinate fallback.
        self.memory._contradict(self.lookup(menu("GO"))[-1])
        self.assertIsNone(self.lookup(view, prev))

    def test_title_tap_supported_by_whole_row_keeps_its_own_edge(self):
        page = menu("Title")
        for y, bottom in ((300, 350), (380, 420)):
            tap = replace(self.tap, target="$difficulty", points=(500, y),
                          target_box=(200, 250, 800, bottom))
            key = self.memory.learn(self.goal, page, "tap", "battle", points=tap.points,
                                    edge=dict(describe(tap, page), object="battle"))
            if y == 300:
                title = key
        self.memory.history[key].successes = 100
        for _ in range(2):
            step = self.lookup(page)
            self.assertEqual((step[3], step[4]), ((500, 300), title))
            self.memory.edges = dict(reversed(self.memory.edges.items()))

    def test_missing_shortcut_can_use_another_demonstration_on_same_page(self):
        page = np.maximum(menu("Fast"), menu("Open", 550))
        for label, y, dest in (("Fast", 300, "battle"), ("Open", 550, "detail")):
            tap = replace(self.tap, target=label, points=(500, y), target_box=(200, y-50, 800, y+50))
            key = self.memory.learn(self.goal, page, "tap", "battle", points=tap.points,
                                    edge=dict(describe(tap, page), object=dest))
        self.learn("detail", "GO", "battle")
        observed = self.memory.confirmed[key]
        self.assertEqual(self.memory.recommend(self.goal, observed, screen=menu("Open", 550))[3], (500, 550))

    def test_missing_control_on_a_known_route_cannot_fall_through_to_permanent_footer(self):
        page = np.maximum(menu("Open"), menu("Home", 900))
        tap = replace(self.tap, state="list", target="Open")
        key = self.memory.learn(self.goal, page, "tap", "battle", points=tap.points,
                                edge=dict(describe(tap, page), object="battle"))
        self.learn("other", "Home", "map")
        changed = np.maximum(menu("Other"), menu("Home", 900))
        # Isolate localization from recognition: the source was already identified.
        observed = self.memory.confirmed[key]
        self.assertIsNone(self.memory.recommend(self.goal, observed, screen=changed))
        self.assertEqual(self.memory.last_miss, "target_missing")

    def test_observed_frame_connects_shared_navigation_to_current_private_loadout_only(self):
        public = "event_run:shared-v1"
        self.memory.goals = (self.goal, public)
        self.learn("detail", "GO", "battle")
        from .visual_memory import menu_vector
        for label, after in (("Open", "GO"), ("Back", "Other")):
            image = menu(label)
            tap = replace(self.tap, state="list", target=label)
            self.memory.learn(public, image, "tap", "battle", points=tap.points,
                              edge=describe(tap, image), after=menu_vector(menu(after)))
        view = np.maximum(menu("Open", 550), menu("Back", 800))
        self.assertEqual(self.memory.recommend(public, view, screen=view, previous=dict(object="list"))[3], (500, 550))
        self.memory.goals = ("loadout:other", public)
        self.assertIsNone(self.memory.recommend(public, view, screen=view, previous=dict(object="list")))

    def test_equal_routes_remain_ambiguous(self):
        self.learn("list", "OPEN", "detail")
        self.learn("list", "OTHER", "detail")
        self.learn("detail", "GO", "battle")
        view = np.maximum(menu("OPEN", 550), menu("OTHER", 800))
        self.assertIsNone(self.lookup(view, dict(object="list")))

    def test_parameter_votes_do_not_transfer_to_a_different_live_target(self):
        for name, label in (("$event", "OPEN"), ("$difficulty", "HOME")):
            tap = replace(self.tap, target=name)
            image = menu(label)
            self.memory.learn(self.goal, image, "tap", "battle", points=tap.points, edge=describe(tap, image))
        view = np.maximum(menu("OPEN", 550), menu("HOME", 800))
        for x in (510, 520):
            self.memory.learn(self.goal, view, "tap", "battle", points=(x, 550),
                              edge=dict(subject="list", target="$difficulty", relation="open"))
        self.assertIsNone(self.lookup(view))
        self.assertEqual(self.memory.last_miss, "ambiguous")

    def test_duplicate_targets_and_missing_labels(self):
        self.assertIsNone(self.lookup(menu("NEW")))
        self.assertEqual(self.memory.last_miss, "no_memory")
        self.learn("list", "ROW", "detail")
        self.assertIsNone(self.lookup(menu("NEW"), dict(object="list")))
        self.assertEqual(self.memory.last_miss, "target_missing")
        self.assertIsNone(self.lookup(np.maximum(menu("ROW"), menu("ROW", 600)), dict(object="list")))
        self.assertEqual(self.memory.last_miss, "ambiguous")

    def test_same_template_different_offsets_and_contradicted_replay(self):
        self.learn("list", "ROW", "detail")
        self.learn("list", "ROW", "detail", x=510)
        point = self.lookup(menu("ROW", 600))
        self.assertEqual(point[3], (510, 600))
        self.memory._contradict(point[-1])
        self.assertEqual(self.lookup(menu("ROW", 600))[3], (500, 600))

    def test_replay_fills_a_previously_unknown_destination(self):
        self.learn("home", "OPEN", "")
        self.memory.flush()
        self.memory.refresh()
        key = self.lookup(menu("OPEN"))[-1]
        self.memory.learn(self.goal, menu("OPEN"), "tap", "battle", replay=key, edge=dict(object="list"))
        self.assertEqual(self.memory.edges[key]["object"], "list")
        self.memory.flush()
        self.memory.refresh()
        self.assertEqual(self.memory.edges[key]["object"], "list")

    def test_unmatched_screen_and_count_once_at_handoff(self):
        self.memory.learn(self.goal, menu("OLD"), "tap", "battle", points=self.tap.points)
        self.assertIsNone(self.lookup(menu("NEW")))
        self.assertEqual(self.memory.last_miss, "visual_mismatch")
        self.memory.nav_miss(self.memory.last_miss)
        self.assertEqual(self.memory.counts["nav_miss_visual_mismatch"], 1)

    def test_prediction_is_prepared_once_and_only_probes_the_expected_label(self):
        self.learn("home", "OPEN", "list")
        self.learn("list", "ROW", "detail")
        self.learn("detail", "NEXT", "battle")
        self.memory.flush()
        memory = Memory(self.tenant, {})
        previous = dict(subject="home", relation="choose", target="OPEN")
        with self.assertNumQueries(0), patch.object(memory, "_next_steps", wraps=memory._next_steps) as walk:
            prepared = memory.predict(self.goal, previous)
            other = menu("NEXT", 700)
            with patch.object(memory, "_context", side_effect=AssertionError("full lookup on moving frame")):
                self.assertIsNone(memory.match_prediction(prepared, other))
                for level in (64, 128):
                    screen = np.maximum(menu("ROW", 450), other)
                    screen[100:410] = level
                    step = memory.match_prediction(prepared, screen)
                    self.assertEqual(step[3], (500, 450))
            # Ordinary review can still find a different target if the prediction missed.
            fallback = memory.recommend(self.goal, other, screen=other, previous=previous, prepared=prepared)
            self.assertEqual(fallback[3], (500, 700))
            walk.assert_called_once()

    def test_prepared_prediction_respects_scope_and_new_contradictions(self):
        self.learn("list", "ROW", "detail")
        previous = dict(object="list")
        self.assertIsNone(self.memory.predict("loadout:1:1:goal-v2", previous))
        prepared = self.memory.predict(self.goal, previous)
        row = menu("ROW")
        self.assertIsNone(self.memory.match_prediction(prepared, np.maximum(row, menu("ROW", 600))))
        key = self.memory.match_prediction(prepared, row)[-1]
        self.memory._contradict(key)
        self.assertIsNone(self.memory.match_prediction(prepared, row))
        self.assertIsNone(self.memory.predict(self.goal, previous))

    def test_adaptive_hits_count_consumed_proposals_only(self):
        self.learn("list", "ROW", "detail")
        prepared = self.memory.predict(self.goal, dict(object="list"))
        with patch("portal.visual_memory.match_target", return_value=((500, 600), "adaptive")):
            for _ in range(3):
                step = self.memory.match_prediction(prepared, menu("ROW", 600))
            self.assertNotIn("adaptive_hits", self.memory.counts)
            self.memory.hint(step, None)
            self.assertEqual(self.memory.counts["adaptive_hits"], 1)
        self.memory.hint(self.lookup(menu("ROW", 600)), None)
        self.assertEqual(self.memory.counts["adaptive_hits"], 1)

    def test_different_demonstration_boxes_on_one_control_can_agree(self):
        self.learn("list", "OPEN", "detail")
        self.tap = replace(self.tap, target_box=(220, 235, 790, 370))
        self.learn("list", "OPEN", "detail", x=530)
        self.memory.flush()
        self.memory.refresh()
        view = menu("OPEN", 550)
        step = self.lookup(view)
        self.assertIsNotNone(step)
        self.assertIn(step[3], {(500, 550), (530, 550)})
        prediction = self.memory.predict(self.goal, dict(object="list"))
        self.assertEqual(self.memory.match_prediction(prediction, view), step)

    def demonstrate_button(self, cue, name, bound, x, box):
        image = menu("OPEN")
        tap = replace(self.tap, state="list", target=name, points=(x, 300), target_box=box)
        edge = dict(describe(tap, image), object="detail", duration_ms=800, bound=bound)
        self.memory.learn(self.goal, image, "tap", "battle", points=tap.points, edge=edge, landmark=cue)

    def test_aliases_agree_only_when_all_taps_are_inside_every_live_crop(self):
        self.demonstrate_button("a", "OPEN", "common", 500, (220, 235, 790, 370))
        self.demonstrate_button("b", "Open menu", "common", 530, (200, 250, 800, 350))
        self.memory.flush()
        self.memory.refresh()
        frame = menu("OPEN", 550)
        self.assertIn(self.lookup(frame)[3], {(500, 550), (530, 550)})
        self.demonstrate_button("c", "Other", "common", 380, (200, 250, 410, 350))
        self.assertIsNone(self.lookup(frame))
        self.assertEqual(self.memory.last_miss, "ambiguous")

    def test_same_pixels_do_not_merge_different_parameters_or_bindings(self):
        for name, bound in (("$deck", "tier"), ("$difficulty", "other"), ("Open", "common")):
            with self.subTest(name=name):
                self.memory = Memory(self.tenant, {})
                self.demonstrate_button("a", "$difficulty", "tier", 500, (200, 250, 800, 350))
                self.demonstrate_button("b", name, bound, 500, (200, 250, 800, 350))
                self.assertIsNone(self.lookup(menu("OPEN")))
                self.assertEqual(self.memory.last_miss, "ambiguous")

    def test_matching_names_on_different_controls_still_conflict(self):
        for label in ("ALPHA", "BETA"):
            image = menu(label)
            tap = replace(self.tap, state="list", target="choose")
            edge = dict(describe(tap, image), object="detail", duration_ms=800)
            self.memory.learn(self.goal, image, "tap", "battle", points=tap.points, edge=edge)
        self.assertIsNone(self.lookup(np.maximum(menu("ALPHA", 450), menu("BETA", 700))))
        self.assertEqual(self.memory.last_miss, "ambiguous")
