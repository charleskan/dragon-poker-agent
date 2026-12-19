"""Recovery is an observation, a locally grounded input, then a confirmed result."""
from threading import Event
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase

from drapo.vision_agent import RecoveryDecision, VisionError
from types import SimpleNamespace
from .menus import UnsafeMenu
from .models import Tenant
from .test_vmos_navigation import Phone, decision, screen
from .visual_memory import Memory
from .vmos_route import NavigationIncomplete
from .vmos_visit import StaleTap, VmosVisit


UNKNOWN = decision("unknown")
HOME = decision("home")
CLOSE = RecoveryDecision("tap", None, None, None, points=(500, 500))
NOTICE = [dict(text="お知らせ", x=220, y=530, w=85, h=25, confidence=.99),
          dict(text="閉じる", x=246, y=586, w=48, h=28, confidence=.99)]


def notice():
    image = screen(banner=55)
    image[588:613:3, 250:290] = 230
    return image


def visit(*images, memory=None):
    v = VmosVisit(Mock(), Mock())
    v.phone, v.sequence, v.guard = Phone(*images), None, Event()
    v.runner, v.memory, v.rental, v.pause = Mock(), memory or Mock(), Mock(), Mock()
    v.identity.owns.side_effect = lambda im: im[43, 18, 0] == 1
    return v


class VisitUnknown(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))
        self.read = self.enterContext(patch("portal.vmos_visit.read_menu"))
        self.ocr = self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        self.recover = self.enterContext(patch("drapo.vision_agent.recover", return_value=decision("finish")))
        self.v = visit(screen(banner=32), screen(banner=88), screen(banner=170), screen(banner=170))

    def test_first_unknown_reobserved_before_any_escalation(self):
        self.read.side_effect = [UNKNOWN, HOME]
        self.v.login()
        self.recover.assert_not_called()
        self.assertEqual(self.read.call_count, 2)
        frames = self.read.call_args.kwargs["history"]
        self.assertEqual([f.seq for f in frames], [1, 2])
        self.assertEqual([f.image[600, 0, 0] for f in frames], [32, 88])
        self.assertTrue(all(not f.image[:71, :137].any() for f in frames))
        self.assertFalse(self.v.phone.actions)

    @patch.dict("os.environ", DRAPO_MENU_FRAMES="off", DRAPO_MENU_RECOVERY="off")
    def test_single_frame_mode_and_disabled_recovery_still_require_a_fresh_read(self):
        self.read.return_value = UNKNOWN
        v = visit(screen(banner=20), screen(banner=160))
        with self.assertRaises(NavigationIncomplete):
            v.login()
        self.assertEqual([[f.seq for f in c.kwargs["history"]] for c in self.read.call_args_list], [[1], [2]])
        self.recover.assert_not_called()
        self.assertFalse(v.phone.actions)

    def test_wait_needs_fresh_special_target(self):
        self.read.side_effect = [HOME, UNKNOWN, UNKNOWN, decision("special", (314, 949))]
        self.v.login()
        self.v.open_special()
        self.recover.assert_called_once()
        frames, = self.recover.call_args.args
        self.assertEqual([f.seq for f in frames], [1, 2])
        self.assertNotIn("options", self.recover.call_args.kwargs)
        self.assertEqual(self.recover.call_args.kwargs["phase"], "home")
        self.assertEqual(self.v.phone.actions, [(4, dict(op="tap", x=628, y=1898))])
        self.v.memory.record.assert_not_called()

    def test_unresolved_step_never_retries_the_same_request(self):
        self.read.return_value = UNKNOWN
        self.recover.return_value = decision("wait")
        self.v.pause.side_effect = lambda delay: setattr(self.v, "args", SimpleNamespace(vmos_until=0)) if self.recover.called else None
        with self.assertRaises(NavigationIncomplete):
            self.v.login()
        self.recover.assert_called_once()
        self.assertFalse(self.v.phone.actions)

    def test_each_verified_step_has_a_separate_recovery_budget(self):
        v = visit(*(screen(banner=x) for x in (20, 40, 60, 80, 100, 100)))
        self.read.side_effect = [UNKNOWN, UNKNOWN, HOME, UNKNOWN, UNKNOWN, decision("special", (288, 960))]
        v.login()
        v.open_special()
        self.assertEqual(self.recover.call_count, 2)
        self.assertEqual([[f.seq for f in c.args[0]] for c in self.recover.call_args_list], [[1, 2], [3, 4]])
        self.assertEqual(v.phone.actions, [(6, dict(op="tap", x=576, y=1920))])

    def test_provider_timeout_is_not_a_click_or_credential_risk(self):
        self.read.return_value = UNKNOWN
        self.recover.side_effect = VisionError("timeout", called=True)
        with self.assertRaises(NavigationIncomplete):
            self.v.login()
        self.assertEqual(self.v.runner.screen_log.decision.call_args.kwargs["reason"], "model_timeout")
        self.assertFalse(self.v.phone.actions)

    def test_jev_can_abstain_on_a_shop_notice_and_the_agent_can_return_control(self):
        self.ocr.return_value = [{"text": "購入"}]
        self.read.side_effect = [decision("wait"), decision("stop"), HOME]
        self.v.login()
        self.recover.assert_called_once()
        self.assertFalse(self.v.phone.actions)

    def test_stop_without_payment_evidence_is_incomplete(self):
        self.read.return_value = UNKNOWN
        self.recover.return_value = decision("stop")
        with self.assertRaises(NavigationIncomplete):
            self.v.login()
        self.recover.assert_called_once()
        self.assertFalse(self.v.phone.actions)

    def test_second_frame_with_account_notice_joins_the_agent_history(self):
        self.read.side_effect = [UNKNOWN, UNKNOWN, HOME]
        self.ocr.side_effect = [[], [dict(text="パスワード")], []]
        self.v.login()
        self.recover.assert_called_once()
        self.assertEqual([f.seq for f in self.recover.call_args.args[0]], [1, 2])
        self.assertFalse(self.v.phone.actions)

    def test_no_action_for_changed_role_or_unacknowledged_close(self):
        self.read.return_value = UNKNOWN
        self.recover.return_value = CLOSE
        with patch("portal.vmos_unknown.recognize", return_value=NOTICE):
            v = visit(notice(), notice(), screen(role=2))
            with self.assertRaises(UnsafeMenu):
                v.login()
            self.assertFalse(v.phone.actions)
            v = visit(notice(), notice(), notice())
            v.phone.act = Mock(return_value={})
            with self.assertRaises(UnsafeMenu):
                v.login()
            v.phone.act.assert_called_once()
            v.memory.learn.assert_not_called()

    def test_queue_cannot_extend_a_slow_recovery_proposal(self):
        v = visit(notice(), notice(), notice())
        self.read.return_value = UNKNOWN
        self.recover.return_value = CLOSE
        now = 1.

        def slow_response(*args, **kwargs):
            nonlocal now
            now += 18
            return CLOSE

        def queued(action, *, frame, before_input):
            nonlocal now
            now += 21
            before_input()
            self.fail("queued input outlived the original proposal")

        self.recover.side_effect = slow_response
        v.phone.act = Mock(side_effect=queued)
        with (patch("portal.vmos_unknown.recognize", return_value=NOTICE),
              patch("time.monotonic", side_effect=lambda: now),
              self.assertRaises(StaleTap)):
            v.login()
        v.phone.act.assert_called_once()
        v.memory.learn.assert_not_called()

    def test_agent_receives_remaining_lease_time(self):
        now = 0
        v = self.v
        v.menu_session.clock = lambda: now
        self.read.return_value = UNKNOWN
        v.menu(v.capture(), goal="Read the menu.", options={"home": ("Home", None)})
        v.args = SimpleNamespace(vmos_until=120)
        now = 118
        v.menu(v.capture(), goal="Read the menu.", options={"home": ("Home", None)})
        self.assertEqual(self.read.call_args.kwargs["timeout"], 2)
        self.assertEqual(self.recover.call_args.kwargs["timeout"], 2)
        self.assertFalse(v.phone.actions)


class VerifiedRecovery(TestCase):
    def test_second_job_reuses_verified_notice_but_relocates_button(self):
        tenant = Tenant.objects.create(name="Hero", signature=b"test", provider="vmos",
                                       handover={"vmos": {"installed_code": 42}})
        with (patch("portal.menu_session.recognize", return_value=NOTICE) as local,
              patch("drapo.vision_agent.recover", side_effect=[CLOSE, decision("finish")]) as remote,
              patch("portal.vmos_visit.read_menu", side_effect=[UNKNOWN, HOME, HOME])):
            for count in (1, 2):
                memory = Memory(tenant, {})
                images = [notice(), notice(), notice(), screen(), screen()] if count == 1 else [notice(), notice(), screen()]
                v = visit(*images, memory=memory)
                local.reset_mock()
                v.login()
                self.assertGreaterEqual(local.call_count, 2)
                self.assertEqual(v.phone.actions, [(4-count, dict(op="tap", x=540, y=1200))])
                self.assertEqual(remote.call_count, 2)
                memory.flush()
                row = tenant.transitions.get()
                self.assertEqual((row.action, row.successor, row.success_count), ("tap", "home", count))
