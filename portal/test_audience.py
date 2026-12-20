"""The same job is projected for a player, an operator and the live console."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from .audience import player_job
from .http import Problem
from .models import Job
from .tests import fixtures, url
from .views import snapshot


@override_settings(CLOUD=True, LOCAL=False)
class PlayerMessages(TestCase):
    def setUp(self):
        fixtures(self)

    def test_history_preserves_scan_counts_and_warning_without_worker_diagnostics(self):
        reason = "模型與本地選單核對結果不一致，沒有送出操作。"
        detail = dict(message="已同步角色首頁。看到 3 個活動，核對到 0 個難度。未能核對活動難度頁。" + reason,
                      events=[dict(text="Jev 1.16 正在核對活動"), dict(text="已讀取 3 個活動。", t=1),
                              dict(text=reason, tone="warn", t=2, route="private")])
        job = Job.objects.create(tenant=self.t, actor=self.u, action="events", active=False,
                                 result="success", detail=detail)
        history, = self.client.get(url(self.t)).json()["history"]
        self.assertEqual((history["job"], history["result"]), (str(job.pk), "success"))
        self.assertIs(history["scanPartial"], True)
        self.assertIn("3 個活動", history["message"])
        self.assertIn("0 個難度", history["message"])
        self.assertIn("未能核對活動難度頁", history["message"])
        self.assertEqual(history["events"][0], dict(text="已讀取 3 個活動。", t=1))
        self.assertEqual(history["events"][1]["tone"], "warn")
        self.assertEqual(history["events"][1]["t"], 2)
        for term in ("Jev", "模型", "本地", "送出操作", "private"):
            self.assertNotIn(term, str(history))
        admin, = self.admin.get(url(self.t)).json()["history"]
        self.assertEqual(admin["message"], detail["message"])
        self.assertEqual(admin["events"], detail["events"])
        job.refresh_from_db()
        self.assertEqual((job.result, job.detail), ("success", detail))

    def test_active_projection_filters_progress_and_errors_without_hiding_game_feedback(self):
        job = Job.objects.create(tenant=self.t, actor=self.u, action="run", result="running")
        for private in ("Jev 1.16", "OpenRouter HTTP 403", "模型與本地選單結果不一致", "OCR",
                        "ADB", "正在擷取畫面", "截圖判讀中", "檢查本機關卡資料", "Poker Engine", "視覺記憶"):
            with self.subTest(private=private):
                job.detail = dict(target=private, message=private,
                                  events=[dict(text=private), dict(text="體力不足，沒有出發")])
                job.save(update_fields=["detail"])
                live = snapshot(self.u, self.t.pk)[0]["progress"]["active"]
                self.assertEqual(live, self.client.get(url(self.t, "progress")).json()["active"])
                self.assertEqual(live["job"], str(job.pk))
                self.assertNotIn(private, str(live))
                self.assertEqual(live["events"], [dict(text="體力不足，沒有出發")])
                with patch("portal.views._check_worker", side_effect=Problem(private, 409)):
                    error = self.client.get("/api/games")
                    self.assertEqual(error.status_code, 409)
                    self.assertNotIn(private, error.json()["error"])
                    self.assertEqual(self.admin.get("/api/games").json()["error"], private)

    def test_round_log_excludes_route_counters(self):
        progress = dict(text="第 2 / 3 輪 · 戰鬥中", t=10)
        detail = dict(action="run", count=3, done=1, phase="battle", routes=dict(replayed=5),
                      route=dict(handler="battle"), events=[progress, dict(text="記憶候選 5 次")])
        self.assertEqual(player_job(detail), dict(action="run", count=3, done=1, phase="battle", events=[progress]))

    def test_old_scan_uses_warning_timeline_but_zero_tiers_alone_is_a_complete_scan(self):
        data = dict(action="events", result="success", message="已掃描 2 個活動，核對到 0 個難度。")
        self.assertIs(player_job(data)["scanPartial"], False)
        warning = "未能核對活動詳情或地下城入口。"
        data["events"] = [dict(text=warning, tone="warn")]
        partial = player_job(data)
        self.assertIs(partial["scanPartial"], True)
        self.assertIn("2 個活動", partial["message"])
        self.assertIn(warning, partial["message"])
        self.assertEqual(player_job(dict(data, message="已完成。"))["message"], warning)
        self.assertIs(player_job(dict(data, scanPartial=False))["scanPartial"], False)
        self.assertIs(player_job(dict(data, result="incomplete"))["scanPartial"], False)

    def test_saved_scan_flag_takes_priority_over_legacy_text_in_both_directions(self):
        for partial, message in ((True, "OpenRouter 未能判讀截圖。"), (False, "部分活動仍待核對。")):
            detail = dict(scanPartial=partial, message=message, scanStage="difficulty", tierCount=2, activityCount=3)
            job = Job.objects.create(tenant=self.t, actor=self.u, action="sync", active=False, result="success",
                                     detail=detail)
            result = self.client.get(url(self.t)).json()["history"][0]
            self.assertEqual(result["job"], str(job.pk))
            self.assertIs(result["scanPartial"], partial)
            self.assertIn("待核對", result["message"])
            self.assertNotIn("OpenRouter", result["message"])
            admin = self.admin.get(url(self.t)).json()["history"][0]
            for key in ("scanStage", "tierCount", "activityCount"):
                self.assertNotIn(key, result)
                self.assertEqual(admin[key], detail[key])

    def test_actionable_warnings_survive_technical_errors(self):
        failed = player_job(dict(action="events", result="incomplete",
                                 message="OCR 失敗。保留上次活動紀錄。"))
        self.assertIn("保留上次活動紀錄", failed["message"])
        paused = player_job(dict(action="run", result="incomplete",
                                 message="Jev 已停止操作。已暫停管理。核對後才可恢復。"))
        self.assertIn("已暫停管理", paused["message"])
        self.assertNotIn("Jev", paused["message"])
