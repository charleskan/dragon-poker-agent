"""Jev routing checks without remote calls, a database or a handset."""

import os
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np
from django.test import SimpleTestCase

from drapo.device import Frame, PACKAGE
from drapo.jev import API
from drapo.jev_engine import JevUnavailableBeforeInput
from drapo.quests import CATALOGUE
from drapo.registration import Unrecognized
from scripts.farm import options
from . import vmos_jev
from .jobs import Runner
from .models import Tenant
from .provision import SetupError
from .tests import synthetic_identity
from .vmos_panels import name_strip
from .vmos_route import V08Identity
from .vmos_runtime import VMOS


class JevWorker(SimpleTestCase):
    def setUp(self):
        self.tenant = Tenant(provider="vmos", signature=synthetic_identity().raw)
        self.runner = SimpleNamespace(action="run", leg_count=1)
        self.args = options(1, "off")
        self.args.quest = "grass"
        self.args.quest_entry = CATALOGUE["grass"]
        self.args.identity = V08Identity(self.tenant.signature)
        self.args.finish_round = Event()
        self.args.report = Mock()
        self.args.vmos_until = 300
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker",
                                    OPENROUTER_API_KEY="synthetic"))

    def selected(self):
        return vmos_jev.configured(self.tenant, self.runner, self.args)

    def test_preflight_is_local_and_closes(self):
        with patch("requests.Session") as session:
            self.assertTrue(self.selected())
            session.return_value.post.assert_not_called()
            session.return_value.close.assert_called_once()
        for key in ("", "private invalid", "private\ninvalid"):
            with patch.dict(os.environ, OPENROUTER_API_KEY=key), self.assertRaises(SetupError) as error:
                self.selected()
            self.assertNotIn("private", str(error.exception))
        with patch.dict(os.environ, DRAPO_COMPONENT="web"), self.assertRaises(SetupError):
            self.selected()

    def test_all_vmos_accounts_use_jev_with_their_own_identity(self):
        for raw in (self.tenant.signature, memoryview(self.tenant.signature)):
            with patch.object(self.tenant, "id", uuid4()), patch.object(self.tenant, "signature", raw):
                self.assertTrue(self.selected())

    def test_nonmatching_jobs_ignore_key(self):
        del os.environ["OPENROUTER_API_KEY"]
        for obj, changes in (
            (self.tenant, dict(provider="adb")),
            (self.runner, dict(action="link", leg_count=2)),
            (self.args, dict(quest="blue", runs=2,
                             sp="absolute", execute=False, inspect_account=Mock())),
        ):
            for key, value in changes.items():
                with self.subTest(key=key), patch.object(obj, key, value, create=True):
                    self.assertFalse(self.selected())

    def test_selected_but_mismatched_identity_or_stage_never_falls_back(self):
        for obj, name, value in ((self.tenant, "signature", b"other"),
                                 (self.args, "identity", None),
                                 (self.args, "quest_entry", CATALOGUE["red"])):
            with self.subTest(name=name), patch.object(obj, name, value), self.assertRaises(SetupError):
                self.selected()

    def test_last_leg_of_longer_job_skips_jev(self):
        del os.environ["OPENROUTER_API_KEY"]
        self.runner.requested_count = 2
        self.assertFalse(self.selected())

    @patch("portal.vmos_jev.monotonic", return_value=100)
    @patch("portal.vmos_jev.JevClient")
    @patch("drapo.jev_engine.run_round", side_effect=[1, 0, Unrecognized("stop")])
    def test_run_is_bounded_and_closes_even_on_failure(self, play, client, clock):
        phone, stop = Mock(), Event()
        for seconds, deadline, result in ((900, 300, 1), (150, 250, 0)):
            self.args.seconds = seconds
            if result == 0:
                self.args.screen_log = Mock()
                self.args.live_frame = Mock()
                self.args.snapshot = Mock()
            self.assertEqual(vmos_jev.run(phone, self.args, stop), result)
            play.assert_called_with(phone, client.return_value, identity=self.args.identity, stop=stop,
                                    finish=self.args.finish_round, deadline=deadline, report=self.args.report,
                                    screen_log=getattr(self.args, "screen_log", None),
                                    live_frame=getattr(self.args, "live_frame", None),
                                    snapshot=getattr(self.args, "snapshot", None))
        with self.assertRaises(Unrecognized):
            vmos_jev.run(phone, self.args, stop)
        self.assertEqual(play.call_count, 3)
        self.assertEqual(client.return_value.close.call_count, 3)

    @patch("portal.vmos_runtime.Client.worker")
    def test_missing_key_blocks_before_vmos_access(self, worker):
        del os.environ["OPENROUTER_API_KEY"]
        with self.assertRaisesRegex(SetupError, "OpenRouter"):
            VMOS(self.tenant, self.runner).run(self.args, Event())
        worker.assert_not_called()

    @patch("requests.Session.post")
    def test_selected_session_skips_legacy_route_even_on_http_failure(self, post):
        # Jev needs neither a calibrated route nor an ADB video stream.
        self.args.jev_enabled = self.selected()
        self.args.vmos_until = monotonic() + 600
        updates = []
        self.runner.set_device = lambda state: None
        self.runner.update = lambda text, **kw: updates.append(text)
        rental = SimpleNamespace(update=lambda: None)
        pixels = np.zeros((1200, 540, 3), np.uint8)
        name_strip(pixels)[:] = self.args.identity.label[:, :, None]
        phone = Mock(spec=["foreground", "observe", "act", "check_game", "cmd"])
        phone.cmd.return_value = b"mInputShown=false"
        phone.foreground.return_value = PACKAGE
        phone.observe.return_value = Frame(pixels, PACKAGE, 1080, 2400, 1)
        post.return_value.status_code = 429
        with self.assertRaisesRegex(JevUnavailableBeforeInput, "Jev"):
            VMOS(self.tenant, self.runner).session(phone, rental, self.args, None, Event())
        self.assertTrue(any("Jev" in text for text in updates))
        post.assert_called_once()
        self.assertEqual(post.call_args.args, (API,))
        phone.act.assert_not_called()

    @patch("portal.jobs.keep_awake")
    @patch("portal.jobs.reader_available", return_value=True)
    @patch.object(VMOS, "run")
    def test_only_clean_pre_input_model_outage_avoids_pool_conflict(self, run, reader, awake):
        self.tenant.handover = {"pool": {"bound": True}}
        self.tenant.label = "offline"
        for error, closed, conflict in ((JevUnavailableBeforeInput, True, False),
                                        (JevUnavailableBeforeInput, False, True),
                                        (Unrecognized, True, True)):
            with self.subTest(error=error, closed=closed), self.settings(TESTING=False, CLOUD=False):
                runner = Runner(self.tenant, "run")
                runner.current = {"phase": "off"}
                runner.pool_closed = closed
                run.side_effect = error("Jev HTTP 429")
                result = runner.live("grass", 1, "off", uuid4().hex)
                self.assertEqual(result, ("incomplete", "Jev HTTP 429"))
                self.assertEqual(getattr(runner, "pool_conflict", False), conflict)
