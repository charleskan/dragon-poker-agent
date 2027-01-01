from base64 import b64encode
from datetime import timedelta
import json
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from fastapi.testclient import TestClient

from . import api
from .models import Job, ScreenIncident
from .screen_log import IMAGE_TTL, MAX_IMAGES, MAX_IMAGE_BYTES
from .selection import selections
from .tests import FAST, STRONG, fixtures, send


ORIGIN = "https://testserver"
JPEG = b"\xff\xd8\xffgame-frame\xff\xd9"
IMAGE_DATA = b64encode(JPEG).decode("ascii")


class SelectionEvidence(SimpleTestCase):
    def test_rule_requires_an_unambiguous_source(self):
        tap = dict(round=1, count=1, frame=30, seq=4, x=320, y=515, target="$difficulty")
        rule = dict(tap, source="rule", source_key="cb" * 16, reference_id=42)
        self.assertEqual(selections([dict(rule, text="PRIVATE")]), [rule])
        for changes in (dict(reference_id=True), dict(reference_id=0), dict(source_key=None),
                        dict(source_key="f"*33), dict(target="row_context"), dict(seq=False), dict(y=1200)):
            self.assertEqual(selections([{**rule, **changes}]), [])
        for source in ("model", "replay"):
            self.assertEqual(selections([dict(rule, source=source)]), [dict(tap, source=source)])
            verified = dict(tap, source=source, source_key="cb" * 16)
            self.assertEqual(selections([dict(verified, text="PRIVATE")]), [verified])
            self.assertEqual(selections([dict(tap, source=source)]), [dict(tap, source=source)])
            for key in (None, "0"*31, "G"*32, False):
                self.assertEqual(selections([dict(verified, source_key=key)]), [])


@override_settings(CLOUD=True, LOCAL=False, ORIGIN=ORIGIN, ORIGIN_HOST="testserver", PASSWORD_HASHERS=FAST)
class MCPDiagnostics(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        self.owner.set_password(STRONG)
        self.owner.save()
        self.admin.force_login(self.owner)
        token = send(self.admin, "/api/mcp/token", {"action": "issue"}).json()["token"]
        self.web = self.enterContext(TestClient(api.create_app(), base_url=ORIGIN))
        self.web.headers.update({"Authorization": "Bearer " + token, "Origin": ORIGIN,
                                 "Accept": "application/json, text/event-stream"})
        self.job = Job.objects.create(tenant=self.t, actor=self.u, action="events", result="incomplete",
                                      active=False, options={"password": "PRIVATE"}, execution="PRIVATE",
                                      detail={"phase": "off", "seconds": 56, "id": "grass", "count": 1, "done": 0,
                                              "message": "未能核對活動清單，保留上次活動紀錄。",
                                              "events": [{"t": 42, "text": "未能完整核對活動，保留已確認的項目。",
                                                          "tone": "warn", "raw": "PRIVATE"}]})
        self.job_id = str(self.job.pk)
        self.incident = ScreenIncident.objects.create(job=self.job, phase="events", screenshot=JPEG)

    def rpc(self, name, **arguments):
        return self.web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": name, "arguments": arguments}})

    def read(self, name, **arguments):
        result = self.rpc(name, **arguments).json()["result"]
        self.assertFalse(result.get("isError"), result)
        self.assertNotIn("PRIVATE", str(result))
        self.assertNotIn(IMAGE_DATA, str(result))
        return json.loads(result["content"][0]["text"])

    def denied(self, name, **arguments):
        with patch("fastapi_mcp.server.logger.exception"):
            result = self.rpc(name, **arguments).json()["result"]
        self.assertTrue(result["isError"])
        self.assertNotIn(IMAGE_DATA, str(result))
        self.assertNotIn("PRIVATE", str(result))

    def test_historical_job_id_and_image_content(self):
        progress = self.read("get_progress", game_id=str(self.t.pk))
        self.assertEqual(progress["job_id"], self.job_id)
        Job.objects.create(tenant=self.t, actor=self.u, action="sync")
        data = self.read("get_job_log", job_id=self.job_id)
        self.assertEqual(data["result"], "incomplete")
        self.assertEqual(data["message"], self.job.detail["message"])
        self.assertEqual(data["seconds"], 56)
        self.assertNotIn("scanPartial", data)
        self.assertEqual(data["events"], [dict(t=42, tone="warn", text=self.job.detail["events"][0]["text"])])
        incident, = data["incidents"]
        self.assertTrue(incident["has_image"])
        self.assertEqual(incident["incident_id"], self.incident.pk)
        result = self.rpc("get_job_screenshot", job_id=self.job_id, incident_id=incident["incident_id"]).json()["result"]
        self.assertEqual(result["content"], [{"type": "image", "data": IMAGE_DATA, "mimeType": "image/jpeg"}])
        self.assertEqual(self.web.get(f"/jobs/{self.job_id}/log").status_code, 404)

    def test_replays_only_known_labels_and_typed_metrics(self):
        self.job.detail.update(
            phase="PRIVATE", message="未能核對活動難度頁。PRIVATE", target="PRIVATE", power="PRIVATE",
            id="PRIVATE", scanStage="event_list", scanPartial=True, activityCount=2, tierCount=3,
            done=True, verified="PRIVATE", events=[None, {"t": 0, "text": "正在核對活動清單"},
                                                   {"t": "PRIVATE", "tone": "PRIVATE", "text": "PRIVATE"}],
            route={"cue": "event_list", "handler": "events", "motion": "PRIVATE", "frames": 2, "secret": "PRIVATE"},
            usage={"0": {"micro_usd": 8, "calls": 1, "secret": "PRIVATE"}, "PRIVATE": {"calls": 1},
                   "1": {"calls": 1, "unpriced": 1, "elapsed_ms": 333, "memory": "PRIVATE"}},
            routes={"local_waits": 4, "wait_success": 2, "vision": 2, "jev": 3, "memory": 2, "replayed": 2, "replay_success": 1,
                    "verified": 0, "local": 4, "recovery": 0, "other": "PRIVATE"})
        self.job.save()
        ScreenIncident.objects.filter(pk=self.incident.pk).update(
            phase="PRIVATE", decisions=[None, {"model": "PRIVATE", "action": "stop", "outcome": "rejected",
                                               "reason": "PRIVATE", "timestamp": "PRIVATE", "raw": "PRIVATE"}])
        data = self.read("get_job_log", job_id=self.job_id)
        self.assertEqual((data["scanStage"], data["scanPartial"], data["activityCount"], data["tierCount"]),
                         ("event_list", True, 2, 3))
        self.assertEqual((data["route"]["cue"], data["route"]["frames"]), ("event_list", 2))
        self.assertEqual(data["usage"]["0"], {"micro_usd": 8, "calls": 1})
        self.assertEqual(data["usage"]["1"], {"calls": 1, "unpriced": 1, "elapsed_ms": 333})
        totals = data["usage_total"]
        self.assertEqual((totals["calls"], totals["micro_usd"], totals["unpriced"], totals["elapsed_ms"]),
                         (2, 8, 1, 333))
        self.assertEqual(data["routes"], dict(local_waits=4, wait_success=2, vision=2, jev=3, memory=2, replayed=2, replay_success=1,
                                              verified=0, local=4, recovery=0))
        self.assertIsNone(data["message"])
        self.assertIsNone(data["id"])
        self.assertNotIn("done", data)
        self.assertEqual(data["events"][0]["text"], "正在核對活動清單")
        self.assertIsNone(data["events"][1]["text"])
        decision, = data["incidents"][0]["decisions"]
        self.assertEqual((decision["action"], decision["reason"]), ("stop", "invalid"))

    def test_usage_rates_use_aggregate_counts_and_require_known_prices(self):
        usage = {"0": dict(calls=1, input_tokens=840, images_sent=2, micro_usd=10, public_hits=2),
                 "1": dict(calls=2, input_tokens=650, images_sent=3, images_repeated=1, micro_usd=15,
                           replayed=1, local_waits=2, new_tiers=2, system1_percent="PRIVATE")}
        self.job.detail["usage"] = usage
        self.job.save()
        totals = self.read("get_job_log", job_id=self.job_id)["usage_total"]
        self.assertEqual((totals["input_tokens"], totals["images_sent"], totals["images_repeated"]), (1490, 5, 1))
        self.assertEqual((totals["public_hits"], totals["system1_percent"], totals["micro_usd_per_new_tier"]),
                         (2, 50, 12.5))
        usage["0"]["unpriced"] = 1
        self.job.save()
        self.assertIsNone(self.read("get_job_log", job_id=self.job_id)["usage_total"]["micro_usd_per_new_tier"])

    def test_navigation_diagnostics_by_round_exclude_unknown_keys(self):
        self.job.detail["usage"] = {"1": dict(nav_miss_ambiguous=2, nav_miss_unknown=3),
                                    "2": dict(nav_miss_ambiguous=1, nav_miss_wait_expired=4)}
        self.job.save()
        log = self.read("get_job_log", job_id=self.job_id)
        self.assertEqual(log["usage"]["1"], {"nav_miss_ambiguous": 2})
        self.assertEqual(log["usage_total"]["nav_miss_ambiguous"], 3)
        self.assertEqual(log["usage_total"]["nav_miss_wait_expired"], 4)

    def test_prediction_and_result_rates_use_totals_and_exclude_waits(self):
        self.job.detail["usage"] = {
            "1": dict(graph_predictions=3, graph_hits=1, adaptive_hits=1, result_replays=1, outcome=2),
            "2": dict(graph_predictions=1, graph_hits=1, adaptive_hits=1, result_replays=2, wait=10),
        }
        self.job.save()
        log = self.read("get_job_log", job_id=self.job_id)
        self.assertEqual(log["usage"]["1"]["result_replays"], 1)
        self.assertEqual(log["usage_total"]["graph_hit_percent"], 50)
        self.assertEqual(log["usage_total"]["adaptive_hits"], 2)
        self.assertEqual(log["usage_total"]["result_replay_percent"], 60)
        self.job.detail["usage"]["1"] = dict(outcome=2)
        self.job.save()
        self.assertIsNone(self.read("get_job_log", job_id=self.job_id)["usage_total"]["result_replay_percent"])

    def test_navigation_and_battle_ratios_are_weighted_and_unavailable_for_legacy_jobs(self):
        usage = {"1": dict(navigation=6, nav_replays=0, battle_ms=1000, local_observe_ms=1000),
                 "2": dict(navigation=2, nav_replays=4, battle_ms=3000, local_observe_ms=1000,
                           replayed=5, replay_success=4, images_sent=10, images_repeated=1)}
        self.job.detail["usage"] = usage
        self.job.save()
        totals = self.read("get_job_log", job_id=self.job_id)["usage_total"]
        self.assertEqual(totals["navigation_replay_percent"], 33.3)
        self.assertEqual(totals["local_observe_percent"], 50)
        self.assertEqual(totals["replay_success_percent"], 80)
        self.assertEqual(totals["repeated_image_percent"], 10)
        self.job.detail["usage"] = {"1": dict(navigation=2, replayed=1)}
        self.job.save()
        totals = self.read("get_job_log", job_id=self.job_id)["usage_total"]
        self.assertIsNone(totals["navigation_replay_percent"])
        self.assertIsNone(totals["local_observe_percent"])

    def test_provider_diagnostics_are_sanitized_again_on_mcp_read(self):
        failed = dict(model="google/gemini-4-neon", action="unknown", outcome="failed", called=True)
        ScreenIncident.objects.filter(pk=self.incident.pk).update(decisions=[
            dict(failed, http_status=402, provider_code=402, provider_message="可用額度不足"),
            dict(failed, http_status=True, provider_code="PRIVATE", provider_message="PRIVATE"),
        ])
        first, second = self.read("get_job_log", job_id=self.job_id)["incidents"][0]["decisions"]
        self.assertEqual((first["http_status"], first["provider_code"], first["provider_message"]),
                         (402, 402, "可用額度不足"))
        for key in ("http_status", "provider_code", "provider_message"):
            self.assertNotIn(key, second)

    def test_scan_counts_distinguish_observed_and_runnable_levels(self):
        message = "已同步角色首頁。已記錄 6 個活動、13 個難度，其中 0 個可刷。未完成活動探索。"
        self.job.detail.update(message=message, tierCount=13, runnableTierCount=0,
                               events=[dict(text="已記錄 6 個活動、13 個難度。")])
        self.job.save()
        data = self.read("get_job_log", job_id=self.job_id)
        self.assertEqual(data["message"], message)
        self.assertEqual(data["events"][0]["text"], "已記錄 6 個活動、13 個難度。")
        self.assertEqual((data["tierCount"], data["runnableTierCount"]), (13, 0))

    def test_scan_diagnostics_keep_safe_warning_and_classified_incident(self):
        warning = "未能核對活動詳情或地下城入口。模型與本地選單核對結果不一致，沒有送出操作。未能確認已返回角色首頁。"
        message = "已同步角色首頁。看到 2 個活動，核對到 1 個難度。" + warning
        self.job.detail.update(message=message, scanPartial=True, scanStage="collab", phase="events",
                               events=[{"t": 23, "text": warning, "tone": "warn"}])
        self.job.save()
        ScreenIncident.objects.filter(pk=self.incident.pk).update(
            phase="collab", decisions=[{"model": "local", "action": "stop", "outcome": "stopped",
                                         "reason": "model_disagreement", "raw": "PRIVATE"}])
        data = self.read("get_job_log", job_id=self.job_id)
        self.assertEqual(data["phase"], "events")
        self.assertEqual(data["message"], message)
        self.assertEqual(data["events"][0]["text"], warning)
        incident, = data["incidents"]
        self.assertEqual(incident["phase"], "collab")
        self.assertEqual(incident["decisions"][0]["reason"], "model_disagreement")

    def test_frame_order_age_and_rejection_cause_survive_mcp_sanitizing(self):
        metrics = dict(model="typesafe/jev-1.16", action="special", outcome="rejected", reason="low_validity",
                       frame_ids=[39, 42], frame_ages_ms=[750, 0], duplicates=2, span_ms=900,
                       input_tokens=1800, cost=.0004, elapsed_ms=350, called=True)
        ScreenIncident.objects.filter(pk=self.incident.pk).update(decisions=[
            dict(metrics, raw="PRIVATE"),
            dict(metrics, frame_ids=["PRIVATE"], frame_ages_ms=[0], cost="PRIVATE", input_tokens=-1),
        ])
        decision, bad = self.read("get_job_log", job_id=self.job_id)["incidents"][0]["decisions"]
        self.assertEqual({key: decision[key] for key in metrics}, metrics)
        self.assertFalse(bad.keys() & {"cost", "input_tokens", "frame_ids", "frame_ages_ms"})

    def test_no_cross_job_or_unscoped_reads(self):
        for tenant in (self.t, self.other):
            other = Job.objects.create(tenant=tenant, actor=self.u, action="run")
            self.denied("get_job_screenshot", job_id=str(other.pk), incident_id=self.incident.pk)
        self.denied("get_job_log", job_id=str(uuid4()))
        self.denied("get_job_log", job_id=self.job_id, include_options=True)
        self.denied("get_job_log", job_id=f"{self.job_id}/incidents/{self.incident.pk}?")
        for invalid in (0, -1, 2**63, True):
            self.denied("get_job_screenshot", job_id=self.job_id, incident_id=invalid)
        for handover in ({"removed": True}, {"pool": {"removing": True}}):
            self.t.handover = handover
            self.t.save()
            self.denied("get_job_log", job_id=self.job_id)
            self.denied("get_job_screenshot", job_id=self.job_id, incident_id=self.incident.pk)
        self.t.handover, self.t.enabled = {}, False
        self.t.save()
        self.denied("get_job_log", job_id=self.job_id)
        self.denied("get_job_screenshot", job_id=self.job_id, incident_id=self.incident.pk)

    def test_image_retention_and_integrity_checked_on_each_read(self):
        row = ScreenIncident.objects.filter(pk=self.incident.pk)
        now = timezone.now()
        for created in (now - IMAGE_TTL, now + timedelta(hours=1)):
            row.update(created=created)
            log = self.read("get_job_log", job_id=self.job_id)
            self.assertFalse(log["incidents"][0]["has_image"])
            self.denied("get_job_screenshot", job_id=self.job_id, incident_id=self.incident.pk)
        for image in (None, b"PRIVATE", b"\xff\xd8\xff" + bytes(MAX_IMAGE_BYTES) + b"\xff\xd9"):
            row.update(created=now, screenshot=image)
            self.denied("get_job_screenshot", job_id=self.job_id, incident_id=self.incident.pk)

    def test_retained_error_images_are_retrievable_across_phases(self):
        for phase in ("unknown", "login", "download", "transfer"):
            with self.subTest(phase=phase):
                ScreenIncident.objects.filter(pk=self.incident.pk).update(phase=phase)
                item, = self.read("get_job_log", job_id=self.job_id)["incidents"]
                self.assertEqual(item["phase"], phase)
                self.assertTrue(item["has_image"])
                response = self.rpc("get_job_screenshot", job_id=self.job_id, incident_id=item["incident_id"])
                self.assertEqual(response.json()["result"]["content"][0]["data"], IMAGE_DATA)

    def test_handoffs_survive_local_acknowledgements(self):
        ScreenIncident.objects.filter(pk=self.incident.pk).update(decisions=[
            {"called": True, "memory_miss": "target_missing"}, *([{}] * 12), {"called": True}])
        decisions = self.read("get_job_log", job_id=self.job_id)["incidents"][0]["decisions"]
        self.assertEqual(len(decisions), 11)
        self.assertEqual(decisions[0]["memory_miss"], "target_missing")
        self.assertTrue(decisions[-1]["called"])

    def test_bounded_history_keeps_available_images(self):
        ScreenIncident.objects.bulk_create([ScreenIncident(job=self.job, phase="sync", decisions=[{}] * 18)
                                            for _ in range(MAX_IMAGES + 1)])
        data = self.read("get_job_log", job_id=self.job_id)
        self.assertTrue(data["moreIncidents"])
        self.assertEqual(len(data["incidents"]), MAX_IMAGES)
        self.assertEqual(len(data["incidents"][0]["decisions"]), 10)
        self.assertEqual(data["incidents"][-1]["incident_id"], self.incident.pk)

    @override_settings(CLOUD=False)
    def test_local_log_excludes_cloud_screens(self):
        self.assertEqual(self.read("get_job_log", job_id=self.job_id)["incidents"], [])
        self.denied("get_job_screenshot", job_id=self.job_id, incident_id=self.incident.pk)

    def test_admin_rights_rechecked_for_both_reads(self):
        self.owner.is_superuser = False
        self.owner.save()
        self.assertEqual(self.rpc("get_job_log", job_id=self.job_id).status_code, 401)
        response = self.rpc("get_job_screenshot", job_id=self.job_id, incident_id=self.incident.pk)
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(IMAGE_DATA, response.text)
