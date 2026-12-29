from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import cv2 as cv
import numpy as np
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from .cloud_vision import event_key, event_quests
from .models import Job, Knowledge, MCPTestGrant, ScreenIncident, Tenant, VisualTransition
from .screen_log import ScreenLog
from .targets import binding, digest
from .tier_rule import current_reference, propose, recheck
from .visual_memory import Memory
from .vmos_route import V08Route


class TierRule(TestCase):
    def setUp(self):
        self.rows = [(320, "銀★4"), (470, "金★5")]
        data = [dict(jp="Event", level="Level " + rank, cost=i+8, row=i, until=None)
                for i, (_, rank) in enumerate(self.rows)]
        events = {event_key(d, vmos=True): d for d in data}
        catalogue = dict(events=events, keys=list(events), build="42")
        source, target = event_quests(catalogue, vmos=True)
        tenant = Tenant.objects.create(name="A", signature=b"A", provider="vmos", activities=catalogue,
                                       handover={"vmos": {"installed_code": 42}})
        user = User.objects.create(username="operator", is_superuser=True, password="usable")
        memory = self.memory = Memory(tenant, {}, target)
        scope = memory._scopes(V08Route.shared_key, quest=source)[0]
        key = scope, "cue", "tap", "battle"
        self.edge = VisualTransition.objects.create(tenant=tenant, scope=scope, cue="cue", action="tap",
                                                    successor="battle", vector=b"", game_version="42")
        Knowledge.objects.create(transition=self.edge, target="$difficulty", example=digest(source.jp),
                                 bound=binding("$difficulty", source))
        memory.confirmed[key] = b""
        image = self.image = np.zeros((1200, 540, 3), np.uint8)
        for y, _ in self.rows:
            image[y-35:y+12, 273:531:3] = 190
        options = dict(tenant=tenant, actor=user, action="run")
        ids = []
        self.refs = []
        for kind in ("model", "replay", "replay"):
            trace = ScreenLog(None, "")
            trace.round = "1"
            trace.record_reuse(memory, key, kind+"_verified", "tap")
            self.token = trace.reuse_trace[0]["key"]
            job = Job.objects.create(**options, result="success", active=False, detail=dict(
                id=source.key, count=1, done=1, reuse_trace=list(trace.reuse_trace)))
            ids.append(str(job.pk))
            tap = dict(round=1, count=1, x=378, y=300, frame=2, seq=3, target="$difficulty", source=kind)
            self.refs.append(ScreenIncident.objects.create(job=job, created=job.created, phase="selection",
                decisions=[tap], screenshot=cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 98])[1].tobytes()))
        job = Job.objects.create(**options, result="running", execution="worker", options={"testRun": True},
                                 detail=dict(id=target.key, count=1))
        self.grant = MCPTestGrant.objects.create(user=user, tenant=tenant, all_stages=True, sync_role=True,
            scan_events=True, auth_hash=user.get_session_auth_hash(), stage_ids=[], rounds=5, job_ids=ids+[str(job.pk)])
        self.session = SimpleNamespace(memory=memory, tier_attempted=False, log=ScreenLog(job.pk, job.execution),
                                       until=monotonic()+30, frames=[SimpleNamespace(at=monotonic())])
        self.identity = self.enterContext(patch("portal.vmos_route.V08Identity")).return_value
        self.identity.owns.return_value = True
        self.enterContext(patch("portal.tier_rule.badge_rows", return_value=self.rows))
        self.ocr = self.enterContext(patch("drapo.linux_ocr.read", return_value=[
            dict(y=(y+20-185)*1200/913, text=f"STP{i+8}消費") for i, (y, _) in enumerate(self.rows)]))

    @override_settings(SECRET_KEY="worker-secret")
    def test_latest_agreeing_receipt_and_same_frame_guard(self):
        rule = propose(self.session, self.image)
        self.assertEqual((rule["ref"], rule["key"], rule["points"]), (self.refs[-1].pk, self.token, (700, 375)))
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.reset_mock()
        self.assertTrue(recheck(rule, self.image, self.memory))
        blocked = self.image.copy()
        blocked[485:500, 300:370] = 255
        self.assertFalse(recheck(rule, blocked, self.memory))
        self.identity.owns.return_value = False
        self.assertFalse(recheck(rule, self.image, self.memory))
        self.identity.owns.return_value = True
        self.grant.delete()
        self.assertFalse(recheck(rule, self.image, self.memory))
        self.ocr.assert_not_called()

    def test_conflicting_replays_cannot_be_ranked_by_similarity(self):
        ref = self.refs[1]
        ref.decisions[0]["x"] += 1
        ref.save()
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_different_subtitle_same_badges_and_cost(self):
        self.image[435:457, 419:531] = 0
        self.assertIsNone(propose(self.session, self.image))
        self.assertEqual(self.memory.counts["tier_mismatch"], 1)

    def test_missing_teacher(self):
        self.grant.job_ids = self.grant.job_ids[1:]
        self.grant.save()
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_unresolved_failure(self):
        VisualTransition.objects.filter(pk=self.edge.pk).update(failure_count=1, consecutive_failures=1)
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()

    def test_preflight_and_worker_ignore_recovered_failures_and_obsolete_keys(self):
        VisualTransition.objects.filter(pk=self.edge.pk).update(failure_count=1)
        old = self.refs[1].job
        old.detail["reuse_trace"][0]["key"] = "0" * 32
        Job.objects.filter(pk=old.pk).update(detail=old.detail)
        self.assertEqual(propose(self.session, self.image)["ref"], self.refs[-1].pk)
        self.ocr.reset_mock()
        self.assertIsNone(current_reference(self.grant, self.memory.quest))
        Job.objects.filter(pk=self.session.log.job_id).delete()
        self.assertEqual(current_reference(self.grant, self.memory.quest), self.refs[-1].pk)
        self.ocr.assert_not_called()

    def test_expired_grant(self):
        self.grant.expires = timezone.now()
        self.grant.save()
        self.assertIsNone(propose(self.session, self.image))
        self.ocr.assert_not_called()
