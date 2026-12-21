"""The model can hand off several different game screens in a single episode."""
from unittest.mock import Mock, patch

import numpy as np
from django.test import TestCase, override_settings

from .menu_session import MenuSession
from .models import Job, ScreenIncident
from .screen_log import ScreenLog
from .tests import fixtures


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class HandoffIncidents(TestCase):
    def setUp(self):
        fixtures(self)
        self.t.provider = "vmos"
        self.t.save()
        job = Job.objects.create(tenant=self.t, actor=self.u, action="run", execution="cloud", result="running")
        self.log = ScreenLog(job.pk, job.execution)
        self.rows = ScreenIncident.objects.filter(job=job).order_by("pk")
        self.enterContext(patch("portal.diagnostic_image.recognize", return_value=[]))
        self.session = MenuSession(clock=lambda: 10.)
        self.session.review_source = "model"

    def observe(self, seq, phase, level):
        image = np.full((1200, 540, 3), level, np.uint8)
        self.session.read(image, goal="play", options={}, seq=seq, at=seq, phase=phase,
                          reader=None, rows=[], memory=None, screen_log=self.log)

    def test_changed_views_and_revisits_keep_images_without_duplicate_writes(self):
        self.observe(1, "event_run", 180)
        with self.assertNumQueries(0):
            self.observe(2, "event_run", 180)
        self.observe(3, "event_run", 70)
        self.observe(4, "event_run", 180)
        self.observe(5, "results", 180)
        first, second, revisit, results = self.rows
        self.assertTrue(first.screenshot)
        self.assertNotEqual(first.screenshot, second.screenshot)
        self.assertEqual(first.screenshot, revisit.screenshot)
        self.assertEqual(results.phase, "results")

    def test_other_phases_do_not_start_another_episode(self):
        self.session.log = Mock()
        for phase in ("login", "events", "menu"):
            self.session.phase = phase
            self.session._handoff(None)
        self.session.log.unknown.assert_not_called()
