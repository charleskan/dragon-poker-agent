"""Unknown-screen inspection through both authenticated web adapters."""
from datetime import timedelta
from uuid import uuid4

import cv2 as cv
import numpy as np
from django.conf import settings
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from fastapi.testclient import TestClient

from .api import create_app
from .models import Job, ScreenIncident
from .screen_log import MAX_IMAGE_BYTES
from .tests import fixtures, url


LIST = "/api/admin/screen-incidents"
IMAGE = LIST + "/image"
PHOTO = cv.imencode(".jpg", np.zeros((8, 8), np.uint8))[1].tobytes()


@override_settings(CLOUD=True)
class ScreenApi(TestCase):
    def setUp(self):
        fixtures(self)
        self.job = Job.objects.create(tenant=self.t, action="run", active=False)
        self.incident = ScreenIncident.objects.create(job=self.job, phase="stage", screenshot=PHOTO, attempts=2)
        self.image = f"{IMAGE}?id={self.incident.pk}"

    def test_only_cloud_admin_can_inspect(self):
        for endpoint in (LIST, self.image):
            self.assertEqual(Client().get(endpoint).status_code, 401)
            self.assertEqual(self.client.get(endpoint).status_code, 403)
            self.assertEqual(self.admin.post(endpoint).status_code, 405)
            with override_settings(CLOUD=False):
                self.assertEqual(self.admin.get(endpoint).status_code, 403)
        for client in (self.admin, self.client):
            for endpoint in ("/api/games", url(self.t), "/api/console"):
                response = client.get(endpoint)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(LIST.encode(), response.content)
                self.assertNotIn(b'"incidents"', response.content)

    def test_pagination_and_totals_are_scoped_to_filter_not_page(self):
        other = Job.objects.create(tenant=self.other, action="sync", active=False)
        middle = ScreenIncident.objects.create(job=other, phase="sync", attempts=5)
        last = ScreenIncident.objects.create(job=self.job, phase="results", attempts=0)
        first = self.admin.get(LIST, {"limit": 2}).json()
        self.assertEqual((first["episodes"], first["calls"], first["next"]), (3, 7, middle.pk))
        self.assertEqual([r["id"] for r in first["incidents"]], [last.pk, middle.pk])
        self.assertIsNone(first["incidents"][0]["image"])
        second = self.admin.get(LIST, {"limit": 2, "before": first["next"]}).json()
        self.assertEqual((second["episodes"], second["calls"], second["next"]), (3, 7, None))
        record, = second["incidents"]
        self.assertEqual((record["id"], record["image"]), (self.incident.pk, self.image))
        self.assertEqual((record["tenant"], record["job"], record["name"]),
                         (str(self.t.pk), str(self.job.pk), self.t.name))
        self.assertNotIn("screenshot", record)
        filtered = self.admin.get(LIST, {"job": str(self.job.pk), "limit": 1}).json()
        self.assertEqual((filtered["episodes"], filtered["calls"], filtered["next"]), (2, 2, last.pk))
        self.assertEqual(self.admin.get(LIST, {"job": str(uuid4())}).json(),
                         dict(episodes=0, calls=0, next=None, incidents=[]))

    def test_sanitized_decisions_bounded_without_losing_counts(self):
        good = dict(model="agent", action="wait", outcome="waiting", reason="low_confidence",
                    frame_ids=[7, 10], frame_ages_ms=[2100, 0], duplicates=2, span_ms=2500,
                    input_tokens=500, cost=.000012,
                    elapsed_ms=105, confidence=.75, timestamp=timezone.now().isoformat(), called=True)
        bad = dict(good, model="private", reason="private", action=["private"], outcome={"private": 1},
                   frame_ids=list(range(6)), frame_ages_ms=list(range(6)), cost="private", span_ms=-4,
                   confidence=2.5, timestamp="private", elapsed_ms=-1, raw="private")
        ScreenIncident.objects.update(attempts=100, phase="private", decisions=[good] * 99 + [bad])
        response = self.admin.get(LIST)
        self.assertNotIn(b"private", response.content)
        self.assertEqual(response.json()["calls"], 100)
        row, = response.json()["incidents"]
        self.assertEqual(row["phase"], "unknown")
        self.assertEqual(len(row["decisions"]), 50)
        self.assertEqual(row["decisions"][0], good)
        self.assertIsNone(row["decisions"][-1]["confidence"])
        self.assertNotIn("frame_ids", row["decisions"][-1])
        self.assertNotIn("span_ms", row["decisions"][-1])
        ScreenIncident.objects.update(decisions={"raw": "private"})
        self.assertEqual(self.admin.get(LIST).json()["incidents"][0]["decisions"], [])

    def test_image_lookup_rechecks_age_and_removal_before_worker_purge(self):
        response = self.admin.get(self.image)
        self.assertEqual(response.content, PHOTO)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertIn("no-store", response["Cache-Control"])
        ScreenIncident.objects.update(created=timezone.now() - timedelta(days=7, seconds=1))
        self.assertEqual(self.admin.get(self.image).status_code, 404)
        self.assertIsNone(self.admin.get(LIST).json()["incidents"][0]["image"])
        ScreenIncident.objects.update(created=timezone.now())
        self.t.handover = {"removed": True}
        self.t.save()
        self.assertEqual(self.admin.get(self.image).status_code, 404)
        self.assertEqual(self.admin.get(LIST).json(), dict(episodes=0, calls=0, next=None, incidents=[]))

    def test_job_filter_and_image_lookup_show_retained_images_across_phases(self):
        for phase in ("login", "transfer", "download", "unknown"):
            with self.subTest(phase=phase):
                ScreenIncident.objects.update(phase=phase)
                item, = self.admin.get(LIST, {"job": str(self.job.pk)}).json()["incidents"]
                self.assertEqual((item["phase"], item["image"]), (phase, self.image))
                self.assertEqual(self.admin.get(item["image"]).content, PHOTO)

    def test_reject_invalid_queries_and_corrupt_images(self):
        for query in ("limit=0", "limit=51", "before=-1", "before=" + "9"*20, "limit=1&limit=2",
                      "before=", "job=bad", "screenshot=1"):
            self.assertEqual(self.admin.get(LIST + "?" + query).status_code, 400, query)
        for query in ("", "id=1&id=2", "id=0", "id=9223372036854775808", "id=x"):
            self.assertEqual(self.admin.get(IMAGE + "?" + query).status_code, 400, query)
        for blob in (None, b"<html>private</html>", PHOTO + bytes(MAX_IMAGE_BYTES) + PHOTO):
            ScreenIncident.objects.update(screenshot=blob)
            self.assertEqual(self.admin.get(self.image).status_code, 404)


@override_settings(CLOUD=True, LOCAL=False)
class ScreenASGI(TransactionTestCase):
    def test_fastapi_private_jpeg_and_session_revocation(self):
        fixtures(self)
        job = Job.objects.create(tenant=self.t, action="run", active=False)
        ScreenIncident.objects.create(job=job, phase="battle", screenshot=PHOTO)
        with TestClient(create_app(), base_url="https://testserver") as web:
            key = settings.SESSION_COOKIE_NAME
            web.cookies.set(key, self.admin.cookies[key].value)
            page = web.get(LIST)
            self.assertIn("no-store", page.headers["cache-control"])
            image = page.json()["incidents"][0]["image"]
            response = web.get(image)
            self.assertEqual(response.headers["content-type"], "image/jpeg")
            self.assertEqual(response.content, PHOTO)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertEqual(web.get(image, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
            self.owner.is_superuser = False
            self.owner.save()
            self.assertEqual(web.get(image).status_code, 403)
            web.cookies.clear()
            self.assertEqual(web.get(image).status_code, 401)
