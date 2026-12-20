"""Navigation waits exercise the same observer as battle without battle learning."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.stream_menu import ScreenObserver
from drapo.vision_agent import RecoveryDecision
from .menu_session import MenuSession, NavigationIncomplete, Step
from .test_vmos_play_menu import OfflineStream, tool


class NavigationObservation(SimpleTestCase):
    def setUp(self):
        self.memory = Mock()
        self.session = MenuSession()
        self.observer = ScreenObserver()

    def ready(self, at, level=0):
        frame = SimpleNamespace(at=at, pixels=np.full((193, 108, 3), level, np.uint8))
        return self.observer.ready(frame, self.session, self.memory, battle=False)

    def test_replayed_action_waits_for_transition_or_learned_duration(self):
        self.memory.edges = {"key": {"duration_ms": 5500}}
        self.session.pending = Step("goal", "tap", replay="key", sent_at=0)
        self.observer = ScreenObserver(previous=np.zeros((193, 108, 3), np.uint8))
        self.assertFalse(self.ready(0))
        self.assertFalse(self.ready(4))
        self.assertTrue(self.ready(5.5))
        self.assertFalse(self.ready(5.6))
        self.memory.nav_miss.assert_called_once_with("wait_expired")

    def test_learned_entry_waits_through_static_loading_without_assuming_success(self):
        self.memory.edges = {"key": {"duration_ms": 5500, "object": "battle"}}
        self.session.pending = Step("goal", "tap", replay="key", sent_at=1)
        self.assertFalse(self.ready(2))
        self.assertFalse(self.ready(3, 100))
        self.assertFalse(self.ready(6, 100))
        self.assertTrue(self.ready(6.5, 100))
        self.assertIsNotNone(self.session.pending)

    def test_other_destinations_still_wake_early(self):
        self.memory.edges = {"key": {"duration_ms": 5500, "object": "menu"}}
        self.session.pending = Step("goal", "tap", replay="key", sent_at=1)
        self.assertFalse(self.ready(2))
        self.assertTrue(self.ready(3))

    def test_motion_review_is_bounded_and_does_not_train_battle_memory(self):
        reviews = [i / 4 for i in range(26) if self.ready(i / 4, 100 * (i % 2))]
        self.assertEqual(reviews, [3, 6])
        self.assertEqual(self.memory.nav_miss.call_count, 2)
        self.memory.wait_for.assert_not_called()
        self.memory.wait_result.assert_not_called()

    def test_static_learned_wait_has_one_expiry(self):
        self.assertFalse(self.ready(0))
        self.assertTrue(self.ready(1))
        self.session.wait_until = 8
        self.assertFalse(self.ready(7))
        self.assertTrue(self.ready(8))
        self.assertIsNone(self.session.wait_until)
        self.memory.nav_miss.assert_called_once_with("wait_expired")


class NavigationStream(OfflineStream, SimpleTestCase):
    async def test_wait_ignores_animation_until_a_new_control_settles(self):
        original = self.get
        self.memory.wait_for.return_value = None
        settled = []

        async def animate(*args):
            if model.called:
                if self.now < 16:
                    self.frame.image[500:700] = 100 * (self.number % 2)
                else:
                    self.frame.image[500:700] = 200
                    settled.append(self.number)
            return await original(*args)

        self.get = animate
        answers = [RecoveryDecision("wait", None, None, None, ms=60000), tool("stop")]
        with patch("drapo.vision_agent.recover", side_effect=answers) as model, self.assertRaises(NavigationIncomplete):
            await self.run_stream()
        self.assertEqual(model.call_count, 2)
        self.assertGreaterEqual(len(settled), 4)
        self.assertLess(self.now, 19)
        self.phone.act.assert_not_called()
