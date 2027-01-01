from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import cv2 as cv
import numpy as np
from django.contrib.auth.models import User
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from .calendar_reference import reference_huds
from .models import Job, MCPTestGrant, PoolSlot, ScreenIncident, Tenant
from .tests import synthetic_identity
from .vmos_route import V08Identity


@override_settings(CLOUD=True, LOCAL=False, COMPONENT="worker")
class CalendarReference(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.user = User.objects.create_superuser("worker", password="synthetic")
        self.role = V08Identity(synthetic_identity().raw)
        pool = dict(grant="a"*32, owner=self.user.pk, shared=True, paused=True, automatic=True, saved=True, bound=True)
        lease = dict(assigned="test", restored=True, transfer_sent=True, transfer_ack_sent=True,
                     transfer_confirmed=True, download_sent=True, verified=False)
        self.t = Tenant.objects.create(name="test", owner=self.user, provider="vmos", device="test",
                                       signature=self.role.raw, handover=dict(pool=pool, vmos=lease))
        self.origin = Job.objects.create(tenant=self.t, actor=self.user, active=False, result="incomplete",
                                         action="events", created=self.now-timedelta(minutes=5))
        Job.objects.filter(pk=self.origin.pk).update(updated=self.now-timedelta(minutes=4))
        slot = uuid4()
        receipt = dict(at=int(self.now.timestamp())-10, proof="ab"*32)
        detail = dict(recheckHome=True, resumeLogin=True, calendarReceipt=receipt, recheckTransfer=str(self.origin.pk))
        opts = dict(detail, testRun=True, slot=str(slot), sameSlot=str(slot), vmosDownload=False,
                    vmosTransfer=False, rentVmos=False, pool=pool["grant"])
        self.current = Job.objects.create(tenant=self.t, actor=self.user, result="running", action="sync",
                                          detail=detail, options=opts, execution="worker")
        self.runner = SimpleNamespace(job_id=self.current.pk, tenant=self.t, execution="worker", stop=Event(),
                                      calendar_receipt=receipt, recheck_transfer=str(self.origin.pk), same_slot=str(slot),
                                      recheck_home=True, resume_login=True)
        self.slot = PoolSlot.objects.create(pk=slot, sponsor=self.user, days=1, sku=13, price=1, template="test",
                                            job=self.current, tenant=self.t, device=self.t.device)
        self.grant = MCPTestGrant.objects.create(user=self.user, tenant=self.t, digest="1"*64, auth_hash="2"*64,
                                                stage_ids=[], rounds=3, all_stages=True, sync_role=True, scan_events=True,
                                                pool_grant=pool["grant"], job_ids=[str(self.origin.pk), str(self.current.pk)])
        image = np.zeros((1200, 540, 3), dtype=np.uint8)
        image[43:63, 18:126] = self.role.label[:, :, None]
        self.data = cv.imencode(".jpg", image)[1].tobytes()
        self.prior, self.frame = self.add_source(10)

    def add_source(self, age):
        at = self.now - timedelta(minutes=age)
        detail = dict(id="event", done=1, count=1, sent=1, verified=1,
                      plays=[dict(round=1, seq=1, outcome="seen_on_field")])
        job = Job.objects.create(tenant=self.t, actor=self.user, action="run", active=False, result="success",
                                 created=at, detail=detail)
        Job.objects.filter(pk=job.pk).update(updated=at+timedelta(seconds=30))
        self.grant.job_ids.insert(0, str(job.pk))
        self.grant.save(update_fields=["job_ids"])
        tap = dict(target="$difficulty", source="replay", count=1, round=1, x=400, y=330, frame=8, seq=3)
        row = ScreenIncident.objects.create(job=job, phase="selection", created=at+timedelta(seconds=4),
                                            decisions=[tap], screenshot=self.data)
        return job, row

    def test_only_detached_headers_from_three_recent_verified_jobs(self):
        for age in range(11, 18):
            self.add_source(age)
        with patch("portal.calendar_reference.cv.imdecode", wraps=cv.imdecode) as decode:
            rows = reference_huds(self.runner, self.role)
        self.assertEqual(len(rows), 3)
        self.assertEqual(decode.call_count, 3)
        for header in rows:
            self.assertEqual(header.shape, (100, 540, 3))
            self.assertEqual(header.dtype, np.uint8)
            self.assertIsNone(header.base)

    def test_event_requires_a_real_proposal_and_cannot_replace_bad_selection(self):
        event = ScreenIncident.objects.create(job=self.prior, phase="event_run", attempts=1,
                                              created=self.frame.created, screenshot=self.data,
                                              decisions=[dict(action="tap", called=True, outcome="proposed")])
        self.frame.decisions[0]["count"] = 2
        self.frame.save()
        self.assertEqual(reference_huds(self.runner, self.role), ())
        self.frame.delete()
        self.assertEqual(len(reference_huds(self.runner, self.role)), 1)
        event.decisions = []
        event.save()
        self.assertEqual(reference_huds(self.runner, self.role), ())

    def test_authorization_and_evidence_must_still_match(self):
        other = User.objects.create_user("other")
        for obj, change in (
            (self.current, dict(execution="another")),
            (self.current, dict(stop="stop")),
            (self.slot, dict(state="idle")),
            (self.grant, dict(expires=self.now)),
            (self.grant, dict(job_ids=self.grant.job_ids[1:])),
            (self.grant, dict(stage_ids=[], all_stages=False)),
            (self.t, dict(revision=2)),
            (self.prior, dict(actor=other)),
            (self.prior, dict(detail=dict(self.prior.detail, done=0))),
            (self.prior, dict(detail=dict(self.prior.detail, verified=0))),
            (self.prior, dict(detail=dict(self.prior.detail, plays=[]))),
            (self.prior, dict(detail=dict(self.prior.detail, routes={"agentInputs": 1}))),
            (self.frame, dict(created=self.now)),
            (self.frame, dict(created=self.now-timedelta(days=8))),
            (self.frame, dict(phase="login")),
            (self.frame, dict(screenshot=b"invalid")),
            (self.frame, dict(screenshot=cv.imencode(".jpg", np.zeros((50, 50, 3), np.uint8))[1].tobytes())),
            (self.frame, dict(screenshot=cv.imencode(".jpg", np.zeros((1200, 540, 3), np.uint8))[1].tobytes())),
        ):
            with self.subTest(model=type(obj).__name__, field=next(iter(change))), transaction.atomic():
                type(obj).objects.filter(pk=obj.pk).update(**change)
                self.assertEqual(reference_huds(self.runner, self.role), ())
                transaction.set_rollback(True)
