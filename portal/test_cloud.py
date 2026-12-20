"""No external accounts, recordings or network. Runs on both PostgreSQL and SQLite."""
from datetime import timedelta
import os
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from drapo.device import Frame, PACKAGE
from drapo.linux_ocr import lines
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from drapo.semantic import Journey
from drapo.window import FrameWindow
from . import dispatch, jobs
from .cloud_vision import CloudRoute, event_key, event_quests, prepare, preview
from .database import postgres
from .http import Problem
from .menus import HOME, NAV
from .models import Dispatch, Job, VisualTransition
from .tests import fixtures, launch_data, send, synthetic_identity, url
from .visual_memory import PAGES, Memory, classify, embedding, similar


def label(text, x, y, w=84):
    return dict(text=text, x=x, y=y, w=w, h=20, confidence=.96)


HOME_ROWS = [label("ダンジョン", 14, 921), label("スペシャル", 204, 921), label("カード", 199, 1104, 54)]


def screen(identity, seed=4):
    image = np.random.default_rng(seed).integers(0, 255, (1200, 540, 3), dtype=np.uint8)
    image[35:55, 18:126] = cv.cvtColor(identity.label, cv.COLOR_GRAY2BGR)
    return Frame(image, PACKAGE, 1080, 2400, 5)


class LearningTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.identity = synthetic_identity()
        self.t.signature = self.identity.raw
        self.t.save()
        self.frame = screen(self.identity)
        self.quest = CATALOGUE["grass"]
        self.runs = Journey(1, require_home=True, steps=self.quest.steps)
        self.route = CloudRoute(Memory(self.t, {}), self.identity, self.quest)
        self.classifier = self.enterContext(patch("portal.visual_memory.classify", return_value="home"))
        self.ocr = self.enterContext(patch("portal.cloud_vision.recognize", return_value=HOME_ROWS))

    def probe(self, route=None):
        route = route or self.route
        route.probe(self.frame, self.runs, False, lambda: None, lambda: False)
        return route.match(self.frame)

    def learn(self):
        page = self.probe()
        self.assertEqual(page, ("dungeon", {"op": "tap", "x": 112, "y": 1862}))
        self.route.acknowledge(page)
        self.route.observed("everyone")
        self.route.flush()

    def test_cold_unknown_then_warm_after_restart(self):
        self.learn()
        self.classifier.assert_called_once()
        crops, = self.classifier.call_args.args
        for crop, (x, y, w, h) in zip(crops, (HOME, NAV)):
            self.assertTrue(np.array_equal(crop, self.frame.image[y:y+h, x:x+w]))
            self.assertGreater(y, 96)
        saved = self.t.transitions.get()
        self.assertEqual((saved.cue, saved.action, saved.successor), ("home", "dungeon", "everyone"))
        self.assertEqual(len(saved.vector), 512)
        self.assertNotIn(b"PNG", bytes(saved.vector))
        new = CloudRoute(Memory(self.t, {}), self.identity, self.quest)
        self.assertEqual(self.probe(new)[0], "dungeon")
        self.assertEqual(new.memory.counts, {"memory": 1})
        self.classifier.assert_called_once()

    def test_no_learning_on_proposal_or_wrong_transition_or_reset(self):
        page = self.probe()
        self.route.flush()
        self.route.observed("everyone")
        self.route.acknowledge(page)
        self.route.observed("area")
        self.route.acknowledge(self.probe())
        self.route.reset()
        self.route.observed("everyone")
        self.route.flush()
        self.assertFalse(VisualTransition.objects.exists())

    def test_only_matching_event_actions_survive_until_next_verified_page(self):
        route = CloudRoute(Mock(), self.identity, CATALOGUE["ranma-easy"])
        for cue, action, destination in (("special", "special", "event_list"),
                                         ("event_list", "collab", "collab"),
                                         ("collab", "difficulty", "difficulty")):
            page = (cue, {"op": "tap", "x": 20, "y": 50})
            route.candidate = (SimpleNamespace(action=action), (), page, Mock())
            self.assertIsNone(route.last_action)
            route.acknowledge(page)
            self.assertEqual(route.last_action, action)
            route.observed(destination)
            self.assertIsNone(route.last_action)
        route.candidate = (SimpleNamespace(action="collab"), (), page, Mock())
        route.acknowledge(("other", {}))
        self.assertIsNone(route.last_action)
        route.candidate = (SimpleNamespace(action="depart"), (), page, Mock())
        route.acknowledge(page)
        self.assertIsNone(route.last_action)
        route.last_action = "special"
        route.reset()
        self.assertIsNone(route.last_action)

    def test_changed_role_quest_other_tenant_or_corrupt_vector_is_cache_miss(self):
        self.learn()
        for tenant, quest in [(self.other, self.quest), (self.t, CATALOGUE["blue"])]:
            self.probe(CloudRoute(Memory(tenant, {}), self.identity, quest))
        self.t.transitions.update(vector=b"corrupt")
        self.probe(CloudRoute(Memory(self.t, {}), self.identity, self.quest))
        self.assertEqual(self.classifier.call_count, 4)
        self.assertFalse(similar(b"", b""))
        self.assertFalse(similar(b"123", b"123"))
        self.assertFalse(similar(embedding([self.frame.image]), embedding([screen(self.identity, 10).image])))

    def test_fresh_screen_required_and_credentials_blocked(self):
        self.probe()
        changed = screen(self.identity, 10)
        self.assertIsNone(self.route.match(changed))
        self.assertIsNone(self.route.match(self.frame))
        self.ocr.return_value = HOME_ROWS + [label("パスワード", 100, 380)]
        with self.assertRaises(Unrecognized):
            self.probe()
        self.ocr.return_value = HOME_ROWS
        self.frame.image[35:55, 18:126] = 0
        self.assertIsNone(self.probe())
        self.frame.package = "com.android.vending"
        self.assertIsNone(self.probe())
        self.classifier.assert_called_once()

    def test_overlay_vetoes_unchanged_buttons(self):
        self.probe()
        self.frame.image[420:700, 120:390] = 0
        self.assertIsNone(self.route.match(self.frame))

    def test_wrong_answer_and_ambiguous_buttons_do_not_act(self):
        self.classifier.return_value = "depart"
        with self.assertRaises(Unrecognized):
            self.probe()
        self.assertIsNone(self.route.match(self.frame))
        self.ocr.return_value = HOME_ROWS + [HOME_ROWS[0]]
        self.assertIsNone(self.probe())
        self.assertFalse(VisualTransition.objects.exists())

    def test_partial_labels_model_first_then_independent_local_check(self):
        self.ocr.side_effect = [HOME_ROWS[:2], HOME_ROWS]
        self.learn()
        self.assertEqual(self.ocr.call_count, 2)
        self.classifier.assert_called_once()
        self.ocr.side_effect = [HOME_ROWS[:2], HOME_ROWS[:2]]
        another = CloudRoute(Memory(self.t, {}), self.identity, self.quest)
        self.assertIsNone(self.probe(another))
        self.classifier.assert_called_once()

    def test_cancel_during_classification_invalidates_proposal(self):
        stop = Event()
        def slow_answer(_):
            stop.set()
            return "home"
        self.classifier.side_effect = slow_answer
        self.route.probe(self.frame, self.runs, False, lambda: None, stop.is_set)
        self.assertIsNone(self.route.match(self.frame))
        self.assertFalse(self.route.memory.pending)

    def test_call_budget_does_not_disable_verified_matches(self):
        self.learn()
        self.route.memory.calls = 24
        self.assertIsNotNone(self.probe())
        self.frame = screen(self.identity, seed=11)
        with self.assertRaises(Unrecognized):
            self.probe()
        self.classifier.assert_called_once()

    def test_unclipped_screen_never_reaches_menu_classifier(self):
        with self.assertRaises(Unrecognized):
            self.route.memory.classify_menu(self.identity, self.quest.key, [self.frame.image])
        self.classifier.assert_not_called()

    def test_no_slow_path_while_in_battle_and_no_old_window(self):
        self.runs.in_battle = True
        self.assertIsNone(self.probe())
        self.ocr.assert_not_called()
        self.classifier.assert_not_called()
        w = FrameWindow()
        for n in [1, 2]:
            w.push(self.frame.image, at=n/10, received=n/10, number=n, sequence=1, cue="unknown")
        self.assertFalse(self.route.ready(w, 1, self.runs))
        self.assertTrue(self.route.ready(w, .21, self.runs))
        w.reset(2)
        self.assertFalse(self.route.ready(w, 2, self.runs))

    def test_exact_stamina_row_and_one_use_departure_permit(self):
        rows = [label("冒険をはじマローン!", 274, 265), label("STP最大9消費全3戦", 305, 316)]
        self.ocr.return_value = rows
        self.classifier.return_value = "stage"
        self.assertIsNone(self.probe())
        self.runs.home_verified = self.runs.entered_menu = True
        page = self.probe()
        self.assertEqual(page[0], "stage")
        self.assertTrue(self.route.cost_ok(page, self.frame, (9, 21)))
        self.assertFalse(self.route.cost_ok(page, self.frame, (8, 21)))
        rows[-1]["text"] = "STP最大99消費全3戦"
        self.assertIsNone(self.probe())
        self.ocr.return_value = [label("冒険をはじマローン!", 153, 150), label("キャンセル", 82, 646),
                                 label("デッキ", 222, 646), label("OK", 384, 646, 48)]
        self.classifier.return_value = "depart"
        self.assertIsNone(self.probe())
        self.runs.commit(page)
        self.assertEqual(self.probe()[0], "depart")
        self.ocr.return_value[0]["text"] = "別のクエスト"
        self.assertIsNone(self.probe())

    def test_preview_reads_only_the_right_memory(self):
        self.assertIn("0/5", preview(self.t, self.quest)[1])
        self.learn()
        self.assertIn("1/5", preview(self.t, self.quest)[1])
        self.assertIn("0/5", preview(self.t, CATALOGUE["blue"])[1])
        self.classifier.assert_called_once()


class ClassifierTests(TestCase):
    @patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="fake")
    @patch("drapo.vision_agent.get_agent")
    def test_only_enum_and_clipped_labels_cross_boundary(self, get_agent):
        from drapo.vision_agent import VisionError

        crops = [np.zeros((16, 64, 3), dtype=np.uint8)]
        agent = get_agent.return_value
        for answer, expected in [("home", "home"), ("shop", "unknown"), (None, "unknown"),
                                 ({"page": "home", "x": 10}, "unknown"), (["tap"], "unknown")]:
            with self.subTest(answer=answer):
                agent.classify.return_value = answer
                self.assertEqual(classify(crops), expected)
                agent.classify.assert_called_with(crops, PAGES)
        agent.classify.side_effect = VisionError("timeout", called=True)
        self.assertEqual(classify(crops), "unknown")
        get_agent.side_effect = VisionError("unavailable", called=False)
        self.assertEqual(classify(crops), "unknown")

    @patch.dict(os.environ, DRAPO_COMPONENT="web", OPENROUTER_API_KEY="fake")
    @patch("drapo.vision_agent.get_agent")
    def test_fail_closed_outside_worker(self, get_agent):
        with self.assertRaises(Unrecognized):
            classify([np.zeros((16, 64, 3), np.uint8)])
        get_agent.assert_not_called()

    @patch("portal.cloud_vision.reader_available", return_value=True)
    def test_worker_preflight_requires_agent_credentials_and_local_reader(self, reader):
        tenant = SimpleNamespace(signature=synthetic_identity().raw)
        for component, key in [("web", "fake"), ("worker", ""), ("worker", "invalid key")]:
            with self.subTest(component=component, key=key), patch.dict(
                    os.environ, DRAPO_COMPONENT=component, OPENROUTER_API_KEY=key), self.assertRaises(Problem):
                prepare(tenant)
        with patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="fake"):
            prepare(tenant)
            reader.return_value = False
            with self.assertRaises(Problem):
                prepare(tenant)

    def test_normalized_tesseract_boxes_and_confidence(self):
        tsv = "header\n5\t1\t3\t2\t1\t1\t50\t60\t30\t40\t94\t次\n5\t1\t3\t2\t1\t2\t80\t60\t30\t40\t88\tへ"
        item, = lines(tsv, 1080, 2400)
        self.assertEqual(item, dict(x=25, y=30, w=30, h=20, text="次へ", confidence=.91))

    @override_settings(CLOUD=True)
    def test_legacy_vmos_observations_selectable_without_refresh(self):
        from .models import Tenant

        t = Tenant.objects.create(name="A", provider="vmos", handover={"vmos": {"installed_code": 12}})
        old = "2020-01-01T00:00:00+00:00"
        levels = [dict(name=str(i), stp=12 if i < 5 else None, access="open" if i < 5 else "locked")
                  for i in range(39)]
        entries = [dict(jp="祭", level=str(i), row=i, cost=12, until=old) for i in range(5)]
        events = {event_key(data): data for data in entries}
        t.activities = dict(build="12", observations=[dict(title="祭", until=old, levels=levels)],
                            keys=list(events), events=events)
        quests = [q for q in jobs.catalogue_for(t).values() if q.event]
        self.assertEqual(len(quests), 39)
        self.assertEqual(quests[0].key, event_key(entries[0]))
        self.assertIsNone(quests[-1].stp)
        jobs.validate_choice(t, dict(id=quests[-1].key, count=1, sp="off"), live=True)
        self.assertEqual(len(t.activities["keys"]), 5)

        # A complete refresh must retire older reports from other players.
        Tenant.objects.create(name="B", provider="vmos", activities=dict(
            build="12", at=old, public=dict(keys=list(events), events=events)))
        t.activities = dict(build="12", at="2021-01-01T00:00:00+00:00", complete=True)
        self.assertFalse(any(q.event for q in jobs.catalogue_for(t).values()))
        t.activities["complete"] = False
        self.assertEqual(sum(q.event for q in jobs.catalogue_for(t).values()), 5)

    def test_vmos_event_identity_and_nullable_metadata(self):
        data = dict(jp="祭", level="初級", row=0, cost=None, until=None)
        key = event_key(data, vmos=True)
        scan = dict(keys=[key], events={key: data})
        q, = event_quests(scan, vmos=True)
        self.assertTrue(q.event)
        self.assertIsNone(q.stp)
        self.assertIsNone(q.until)
        self.assertFalse(list(event_quests(scan)))
        data.update(row=5, cost=0, until="2020-01-01T00:00:00+00:00")
        self.assertEqual(event_key(data, vmos=True), key)
        q, = event_quests(scan, vmos=True)
        self.assertFalse(q.expired())
        self.assertEqual(q.stp, 0)
        data.update(level="上級")
        self.assertFalse(list(event_quests(scan, vmos=True)))

    def test_untrusted_or_tampered_event_metadata(self):
        data = dict(jp="テスト", level="初級", until="2030-01-01T00:00:00+00:00", row=1, cost=12)
        key = event_key(data)
        scan = dict(keys=[key], events={key: data})
        self.assertTrue(list(event_quests(scan))[0].scanned)
        data["cost"] = 99
        self.assertEqual(list(event_quests(scan)), [])
        self.assertEqual(list(event_quests({})), [])

    def test_database_direct_encrypted_and_redacted(self):
        uri = "postgresql://drapo_owner:secret%40xyz@ep-example.neon.tech/drapo"
        opts = postgres(uri)
        self.assertEqual(opts["PASSWORD"], "secret@xyz")
        self.assertEqual(opts["OPTIONS"]["sslmode"], "verify-full")
        self.assertEqual(opts["OPTIONS"]["channel_binding"], "require")
        for bad in [uri+"?sslmode=disable", uri.replace("ep-example", "ep-example-pooler"), uri+"?channel_binding=disable"]:
            with self.assertRaises(ImproperlyConfigured) as caught:
                postgres(bad)
            self.assertNotIn("secret", str(caught.exception))


@override_settings(CLOUD=True, LOCAL=False)
class QueueTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.invoke = self.enterContext(patch("portal.dispatch.invoke"))
        for tenant in (self.t, self.other):
            tenant.device = tenant.label = tenant.name
            tenant.signature = synthetic_identity().raw
            tenant.save()

    def test_preview_synchronous_no_invocation(self):
        res = send(self.client, url(self.t, "launch"), launch_data(self.t))
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["active"])
        self.assertIn("0/5", res.json()["message"])
        self.invoke.assert_not_called()

    def test_idle_queues_once_web_never_uses_provider(self):
        payload = launch_data(self.t, "refresh")
        with patch("portal.jobs.Runner") as runner:
            for _ in range(2):
                res = send(self.client, url(self.t, "launch"), payload)
                self.assertEqual(res.status_code, 200, res.content)
            runner.assert_not_called()
        self.invoke.assert_called_once()
        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(Dispatch.objects.get().execution, "starting")
        job = Job.objects.get()
        self.assertEqual(job.options["revision"], self.t.revision)
        self.assertTrue(dispatch.stop(job.pk, "stop"))
        with transaction.atomic():
            self.assertFalse(dispatch._claim("test", 4))
        job.refresh_from_db()
        self.assertFalse(job.active)

    def test_permission_revocation_before_claim(self):
        send(self.client, url(self.t, "launch"), launch_data(self.t, "refresh"))
        self.grant.delete()
        with transaction.atomic():
            self.assertEqual(dispatch._claim("test", 4), [])
        self.assertFalse(Job.objects.get().active)

    def test_single_execution_claims_both_tenants_and_handles_commands(self):
        for t in (self.t, self.other):
            send(self.admin, url(t, "launch"), launch_data(t, "refresh"))
        self.invoke.assert_called_once()
        with transaction.atomic():
            one, two = dispatch._claim("exec-one", 4)
            self.assertEqual(dispatch._claim("exec-two", 4), [])
        runner = SimpleNamespace(stop=Event(), finish=Event(), ready=Event(),
                                 store_requested=Event(), play_resume=Event())
        Job.objects.filter(pk=two.pk).update(command="home")
        dispatch._commands({two.pk: (runner, None)}, "exec-one")
        self.assertTrue(runner.ready.is_set())
        self.assertTrue(dispatch.stop(two.pk, "stop"))
        dispatch._commands({two.pk: (runner, None)}, "exec-one")
        self.assertTrue(runner.stop.is_set())
        self.assertEqual(one.execution, two.execution)

    def test_lost_launch_or_expired_worker_not_replayed(self):
        self.invoke.side_effect = TimeoutError()
        res = send(self.client, url(self.t, "launch"), launch_data(self.t, "refresh"))
        self.assertEqual(res.status_code, 503)
        self.assertFalse(Job.objects.get().active)
        dispatch.wake()
        self.invoke.assert_called_once()
        Dispatch.objects.update(execution="interrupted", updated=timezone.now()-timedelta(minutes=4))
        Job.objects.update(execution="interrupted", action="run", active=True)
        dispatch.check_heartbeat()
        self.assertFalse(Job.objects.get().active)
        self.t.refresh_from_db()
        self.assertEqual(self.t.phone_state["state"], "unknown")

    def test_no_standalone_worker_and_sanitized_inventory(self):
        with patch("portal.dispatch.read_inventory") as read:
            dispatch.serve("exec-test", Event(), pause=0)
            read.assert_not_called()
        with patch("drapo.device.api_key", return_value="fake"), patch("drapo.device.Clousd") as api:
            api.return_value.devices.return_value = [{"name": "a", "label": "b", "token": "secret", "url": "example"}]
            self.assertEqual(dispatch.read_inventory(), [{"name": "a", "label": "b"}])
        Dispatch.objects.update(inventory_at=timezone.now(), inventory=[{"label": "b"}])
        self.assertEqual(dispatch.devices(), [{"label": "b"}])
        self.invoke.assert_not_called()


@override_settings(CLOUD=True, LOCAL=False)
class WorkerTests(TransactionTestCase):
    def setUp(self):
        fixtures(self)
        self.enterContext(patch("portal.dispatch.invoke"))
        for tenant in (self.t, self.other):
            tenant.device = tenant.label = tenant.name
            tenant.signature = synthetic_identity().raw
            tenant.save()
            result = send(self.admin, url(tenant, "launch"), launch_data(tenant, "refresh"))
            self.assertEqual(result.status_code, 200, result.content)

    def test_real_runner_two_tenants_share_one_execution(self):
        both_running = Barrier(2, timeout=5)

        class Offline:
            def __init__(self, tenant, runner):
                self.runner = runner
                self.tenant = tenant

            def refresh(self):
                both_running.wait()
                self.runner.set_device("stopped", "$10.00")
                return "success", self.tenant.name

        with patch.dict(jobs.PROVIDERS, {"clousd": Offline}), override_settings(TESTING=False):
            dispatch.serve("job-1", Event(), pause=.04)
        self.assertEqual(Dispatch.objects.get().execution, "")
        self.assertEqual(Job.objects.filter(active=False, result="success", execution="job-1").count(), 2)
        for job in Job.objects.select_related("tenant"):
            self.assertEqual(job.detail["message"], job.tenant.name)
        dispatch.serve("job-2", Event(), pause=0)
        self.assertFalse(Job.objects.filter(execution="job-2").exists())

    def test_cancelled_head_of_queue_does_not_leave_next_job_stranded(self):
        cancelled = Job.objects.get(tenant=self.t)
        self.assertTrue(dispatch.stop(cancelled.pk, "stop"))
        with transaction.atomic():
            claimed, = dispatch._claim("one", 1)
        self.assertEqual(claimed.tenant_id, self.other.pk)
        cancelled.refresh_from_db()
        self.assertFalse(cancelled.active)

    def test_failed_identity_commit_does_not_write_vision_memory(self):
        task = Job.objects.get(tenant=self.t)
        task.action = "link"
        task.save()
        runner = SimpleNamespace(tenant=self.t, stop=Event(), memory=Mock(), new_identity=None)
        jobs.persist(task, runner, "end", {"result": "success"}, {}, {})
        runner.memory.flush.assert_not_called()
        task.refresh_from_db()
        self.assertEqual(task.result, "incomplete")
