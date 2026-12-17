"""Use the confirmed V08 lobby frame before the stream starts at the stage."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase

from drapo.device import Frame, PACKAGE
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from .vmos_route import V08Route
from .vmos_runtime import VMOS


class GrassHomeSnapshotTests(SimpleTestCase):
    def setUp(self):
        self.vm = VMOS(SimpleNamespace(pool=None), Mock(action="run", actor_id=None))
        self.args = SimpleNamespace(vmos_until=300, quest_entry=CATALOGUE["grass"], snapshot=Mock())
        self.args.calibrated = V08Route(Mock(), Mock(), self.args.quest_entry)
        self.phone, self.stop = Mock(), Mock()
        self.stop.is_set.return_value = False
        self.clock = 1.
        self.enterContext(patch("portal.vmos_route.time", monotonic=lambda: self.clock))
        self.stop.wait.side_effect = lambda delay: setattr(self, "clock", self.clock + delay)
        self.phone.foreground.return_value = PACKAGE
        home = ("dungeon", dict(op="tap", x=177, y=1932))
        stage = ("stage", dict(op="tap", x=700, y=569))
        self.frames = [Frame(np.zeros((1200, 540, 3), np.uint8), PACKAGE, 1080, 2400, seq)
                       for seq in (1, 2, 4, 5)]
        self.phone.observe.side_effect = self.frames
        self.enterContext(patch("portal.vmos_route.identify", side_effect=[home, home, stage, stage]))
        self.stream = self.enterContext(patch("portal.vmos_runtime.run_live", return_value=1))

    def test_session_reuses_the_confirmed_home_before_the_stage(self):
        self.phone.act.return_value = {"seq": 3}
        self.assertEqual(self.vm.session(self.phone, Mock(), self.args, None, self.stop), 1)
        self.args.snapshot.assert_called_once_with("dungeon", self.frames[1].image)
        self.assertEqual(self.phone.observe.call_count, 4)
        self.phone.act.assert_called_once()
        self.stream.assert_awaited_once()

    def test_unacknowledged_tap_does_not_record_home(self):
        self.phone.act.return_value = None
        with self.assertRaises(Unrecognized):
            self.vm.session(self.phone, Mock(), self.args, None, self.stop)
        self.args.snapshot.assert_not_called()
        self.stream.assert_not_called()
