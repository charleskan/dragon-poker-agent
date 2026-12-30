from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv
import numpy as np
from django.test import TestCase
from django.utils import timezone

from . import test_semantic_memory as fixture
from .models import Knowledge, VisualTransition
from .replay_frame import replay_template
from .screen_log import ScreenLog
from .test_targets import menu
from .visual_memory import Memory


class TestTemplateReplay(TestCase):
    route = fixture.SemanticMemory.route
    demonstrate = fixture.SemanticMemory.demonstrate

    def setUp(self):
        fixture.SemanticMemory.setUp(self)
        self.tap = replace(self.tap, points=(460, 495), target_box=(40, 460, 960, 535))
        image = menu([f"Stage {i}" for i in range(9)])
        self.proposal = cv.imencode(".jpg", image)[1].tobytes()
        created = timezone.now()
        self.demonstrate("A", [(cv.imdecode(np.frombuffer(self.proposal, np.uint8), cv.IMREAD_COLOR), self.tap)])
        memory = self.route("A").memory
        key, = memory.edges
        log = ScreenLog(self.a.pk, "")
        log.round = "1"
        log.record_reuse(memory, key, "model_verified", "tap")
        detail = dict(reuse_trace=list(log.reuse_trace), reuse_truncated=False)
        self.teacher = SimpleNamespace(created=created, updated=timezone.now(), detail=detail)
        self.job = SimpleNamespace(tenant=self.a, created=timezone.now(), detail=dict(deckGroup=1, spGroup=2))
        image[574:594, 300:322] = 0
        self.sent = cv.imencode(".jpg", image)[1].tobytes()
        self.owns = self.enterContext(patch("portal.vmos_route.V08Identity")).return_value.owns
        self.owns.return_value = True

    def replay(self, **options):
        args = dict(teacher=self.teacher, tap=dict(x=248, y=594), proposal=self.proposal, sent=self.sent)
        return replay_template(self.job, self.quest, self.sent, **(args | options))

    def test_recrop_changes_only_the_in_memory_template_at_the_original_point(self):
        rows = list(VisualTransition.objects.values()), list(Knowledge.objects.values())
        with (patch.object(Memory, "flush", side_effect=AssertionError),
              patch.object(Memory, "learn", side_effect=AssertionError)):
            result = self.replay()
        miss = dict(match="target_missing", recommendation="miss")
        hit = dict(match="same_point", recommendation="same_point")
        self.assertEqual(result, dict(retrospective_only=True, template=dict(
            route="unique", teacher_in_context=True, original=miss, proposal=miss, sent=hit)))
        self.assertEqual(rows, (list(VisualTransition.objects.values()), list(Knowledge.objects.values())))

    def test_unrelated_student_page_still_runs_the_three_recommendations(self):
        blank = cv.imencode(".jpg", np.zeros((1200, 540, 3), np.uint8))[1].tobytes()
        with patch.object(Memory, "recommend", autospec=True, side_effect=Memory.recommend) as recommend:
            result = replay_template(self.job, self.quest, blank, teacher=self.teacher, tap=dict(x=248, y=594),
                                     proposal=self.proposal, sent=self.sent)["template"]
        self.assertIs(result["teacher_in_context"], False)
        self.assertEqual(result["route"], "route_unavailable")
        self.assertEqual(recommend.call_count, 3)
        for name in ("original", "proposal", "sent"):
            self.assertEqual(result[name], dict(match="target_missing", recommendation="miss"))

    def test_missing_route_checks_current_fallback_for_each_template(self):
        with (patch.object(Memory, "_route", return_value=set()),
              patch.object(Memory, "recommend", autospec=True, side_effect=Memory.recommend) as recommend):
            result = self.replay()["template"]
        self.assertEqual(recommend.call_count, 3)
        self.assertEqual(result["route"], "route_unavailable")
        self.assertEqual(result["sent"]["match"], "same_point")
        self.assertEqual(result["sent"]["recommendation"], "same_point")
        with patch.object(Memory, "_route", return_value={"other"}):
            self.assertIsNone(self.replay())

    def test_requires_the_original_proposal_identity_point_and_unique_teacher_trace(self):
        self.assertIsNone(self.replay(proposal=self.sent))
        self.assertIsNone(self.replay(tap=dict(x=249, y=594)))
        for failed in range(3):
            self.owns.side_effect = [i != failed for i in range(3)]
            self.assertIsNone(self.replay())
        self.owns.side_effect = None
        trace = self.teacher.detail["reuse_trace"]
        for bad in ([], trace*2, [dict(trace[0], kind="replay_verified")], [dict(trace[0], round=True)]):
            self.teacher.detail["reuse_trace"] = bad
            self.assertIsNone(self.replay())
        self.teacher.detail.update(reuse_trace=trace, reuse_truncated=True)
        self.assertIsNone(self.replay())

    def test_newly_verified_or_unrelated_teaching_is_excluded(self):
        self.teacher.created = self.teacher.updated
        self.assertIsNone(self.replay())
        VisualTransition.objects.update(verified=self.job.created)
        self.teacher.updated = self.job.created
        self.assertIsNone(self.replay())
