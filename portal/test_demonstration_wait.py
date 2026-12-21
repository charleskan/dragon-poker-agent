"""Reuse timings after a model tap without treating the tap as a local replay."""
from types import SimpleNamespace

from django.test import TestCase

from drapo.stream_menu import ScreenObserver
from drapo.vision_agent import RecoveryDecision
from .menu_session import MenuSession
from .models import Tenant
from .targets import describe
from .test_semantic_memory import menu
from .visual_memory import Memory


class DemonstrationWait(TestCase):
    def setUp(self):
        tenant = Tenant.objects.create(name="A", signature=b"A", provider="vmos",
                                       handover={"vmos": {"installed_code": 42}})
        self.memory = Memory(tenant, {})
        self.goal = "loadout:3:2:goal-v2"
        for subject, label, dest in (("home", "OPEN", "list"), ("list", "ROW", "detail")):
            tap = self.tap(subject, label)
            edge = dict(describe(tap, menu(label)), object=dest, duration_ms=8000)
            self.memory.learn(self.goal, menu(label), "tap", "battle", points=tap.points, edge=edge)
        self.memory.flush()
        self.memory.refresh()
        self.session = MenuSession(clock=lambda: 2.)
        self.observer = ScreenObserver()

    def tap(self, subject, target):
        return RecoveryDecision("tap", None, None, None, points=(500, 300),
                                target_box=(200, 250, 800, 350), state=subject, target=target, intent="choose")

    def demonstrate(self, label):
        step = self.session.read(menu("NEW"), goal="goal", options={}, memory_key=self.goal, seq=1,
                                 at=1, memory=self.memory, phase="event_run", rows=[], reader=None)
        self.assertEqual(step.choice, "unknown")
        self.session.acknowledge(self.tap("home", label))
        self.assertIsNone(self.session.pending.replay)

    def ready(self, at):
        frame = SimpleNamespace(at=at, pixels=menu("LOADING"))
        return self.observer.ready(frame, self.session, self.memory, battle=False)

    def test_duration_from_confirmed_path_survives_reconnect_and_expires(self):
        with self.assertNumQueries(0):
            self.demonstrate("OPEN")
            self.session.discard_frames()
            self.assertFalse(self.ready(3))
            self.assertFalse(self.ready(7))
            self.assertTrue(self.session.predict(menu("ROW", 500)))
            self.assertTrue(self.ready(10))
            self.assertFalse(self.memory.counts.get("replayed"))

    def test_other_target_does_not_inherit_delay(self):
        self.demonstrate("OTHER")
        self.assertFalse(self.ready(3))
        self.assertTrue(self.ready(4))
