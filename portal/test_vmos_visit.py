from datetime import timedelta
from hashlib import sha256
import json
import os
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np
from requests import Response
from django.test import TestCase
from django.utils import timezone

from drapo.device import PACKAGE
from drapo.jev import Box, Decision
from drapo.quests import Quest
from drapo.vision_agent import RecoveryDecision
from drapo.registration import Unrecognized
from scripts.vmos_android import V08
from .models import Tenant
from .tests import synthetic_identity
from .transfer_screen import Page, UNKNOWN
from .visual_memory import Memory
from .vmos_fallback import Proposal, decide
from .vmos_panels import LOGIN_CHECKS, login_prompt
from .vmos_route import V08Identity
from .vmos_transfer import Transfer
from .vmos_visit import StaleTap, VmosVisit


FINISH = RecoveryDecision("finish", None, None, None)


class VisitTests(TestCase):
    async def test_event_exploration_uses_long_visit_budget_within_the_lease(self):
        for events, enrol, remaining, expected in [(True, None, 3000, 2200), (False, None, 3000, 820),
                                                    (True, None, 400, 400), (False, Mock(), 3000, 2200)]:
            visit = VmosVisit(Mock(), Mock(), events_only=events, enrol=enrol)
            stop = Event()
            with patch("portal.vmos_visit.time.monotonic", return_value=100), patch("portal.vmos_visit.asyncio.to_thread"):
                await visit(Mock(), SimpleNamespace(vmos_until=100+remaining), stop)
                self.assertEqual(visit.guard.seconds, expected)
                self.assertEqual(visit.navigation_deadline, 100+expected)
                stop.set()
                self.assertTrue(visit.guard.is_set())

    def setUp(self):
        self.v = v = VmosVisit(None, Mock())
        tenant = SimpleNamespace(pool={"bound": False, "saved": True})
        v.runner = SimpleNamespace(tenant=tenant, current={}, vmos_download=True, vmos_transfer=True,
                                   screen_log=Mock())
        self.lease = dict(restored=True, transfer_sent=True, transfer_confirmed=True)
        v.rental = SimpleNamespace(t=tenant, lease=self.lease, update=Mock(side_effect=self.lease.update))
        v.args = SimpleNamespace(vmos_until=time.monotonic()+300)
        v.guard, v.phone, v.pause, v.sequence = Event(), Mock(), Mock(), 0
        v.phone.act.side_effect = self.act
        self.inputs = []
        self.decide = self.enterContext(patch("portal.vmos_fallback.decide"))
        self.enterContext(patch("portal.vmos_visit.seen",
                                side_effect=lambda im, k: self.names.get(int(im[0, 0, 0])) == k))
        self.enterContext(patch("portal.vmos_transfer.keyboard", return_value=False))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")))

    def act(self, action, *, frame, before_input):
        before_input()
        self.inputs.append((frame.seq, action))
        return {"seq": frame.seq + 1}

    def screens(self, *names):
        self.names = {0: "unknown", 70: "changed", 110: "download", 120: "home", 130: "notice"}
        levels = {v: k for k, v in self.names.items()}
        frames = iter(names)

        def capture():
            self.v.check()
            image = np.full((1200, 540, 3), levels[next(frames)], np.uint8)
            if self.names[image[0, 0, 0]] == "home":
                image[43:63, 18:126] = synthetic_identity().label[:, :, None]
            image[720:746, 100:170:3] = 230
            image[625:650, 345:375:3] = 230
            image[355:391, 477:512:3] = 230
            self.v.sequence += 1
            return SimpleNamespace(image=image, package=PACKAGE, seq=self.v.sequence, captured=time.monotonic())

        self.v.capture = Mock(side_effect=capture)

    def known_download(self, *targets):
        self.decide.side_effect = decide
        self.v.phone.cmd.return_value = b"mInputShown=false"
        self.enterContext(patch("portal.menu_session.recognize", return_value=[]))
        self.enterContext(patch("portal.vmos_fallback.download_point", side_effect=targets))
        self.enterContext(patch("portal.vmos_update.mandatory_update", return_value=False))
        return self.enterContext(patch("portal.vmos_fallback.read_menu",
                                       return_value=Decision("download", .99, .99, Box(.6, .51, .73, .554, .99))))

    def configure_home_recheck(self):
        v = self.v
        v.runner.recheck_transfer = "original"
        v.runner.recheck_home = True
        v.runner.vmos_download = v.runner.vmos_transfer = False
        v.runner.tenant.pool["bound"] = True
        v.runner.tenant.signature = synthetic_identity().raw
        v.identity = V08Identity(v.runner.tenant.signature)
        self.lease.update(transfer_ack_sent=True, download_sent=True)
        v.phone.screen_log = None
        v.phone.cmd.return_value = b"mInputShown=false"
        v._prepare_login = Mock(side_effect=AssertionError("unexpected login"))
        self.enterContext(patch("portal.vmos_visit.read_menu", side_effect=AssertionError("unexpected model")))
        self.enterContext(patch("portal.vmos_visit.V08Identity.capture", side_effect=AssertionError("unexpected enrolment")))

    def test_home_recheck_only_verifies_two_native_frames_of_the_registered_role(self):
        self.configure_home_recheck()
        self.screens("home", "home")
        self.v.bind()
        self.assertEqual(self.v.capture.call_count, 2)
        self.assertTrue(self.lease["verified"])
        self.assertEqual(len(self.v.images), 1)
        self.assertEqual([c.kwargs for c in self.v.rental.update.call_args_list if c.kwargs],
                         [dict(verified=True, event="已核對還原後的角色名牌")])
        self.v.phone.act.assert_not_called()
        self.decide.assert_not_called()
        self.v.runner.screen_log.remember.assert_not_called()

    def test_login_recovery_requires_a_fresh_visible_control_then_two_native_home_frames(self):
        self.configure_home_recheck()
        self.v.runner.resume_login = True
        self.screens("unknown", "changed", "unknown", "notice", "notice", "home", "home")

        def submit(kind, *, frame, before_input):
            before_input()
            self.lease.setdefault("login_prompts", []).append(kind)
            return {"seq": frame.seq+1}

        self.v.phone.login_tap.side_effect = submit
        prompts = ["bonus", "tap_wait", "bonus", "notice", "notice", "home", "home"]
        with patch("portal.vmos_visit.login_prompt", side_effect=prompts):
            self.v.bind()
        self.assertEqual(self.lease["login_prompts"], ["bonus", "notice"])
        self.assertEqual([c.kwargs["frame"].seq for c in self.v.phone.login_tap.call_args_list], [3, 6])
        self.assertTrue(self.lease["verified"])
        self.v.phone.act.assert_not_called()
        self.decide.assert_not_called()

    def test_login_recovery_rejects_a_calendar_over_the_home_footer_on_either_frame(self):
        self.configure_home_recheck()
        self.v.runner.resume_login = True
        lobby = [dict(text="ガチャ", x=154, y=960, w=55, h=24, confidence=.98)]
        calendar = [dict(lobby[0], text="ログイン3日目", y=145), dict(lobby[0], text="ボーナスプレゼント", y=220)]
        with (patch("portal.vmos_panels.login_rows") as read, patch("portal.vmos_panels.line", return_value="TAP"),
              patch("portal.vmos_panels.seen", return_value=False), patch("portal.vmos_panels.same", return_value=False)):
            for frames in ([calendar, lobby, calendar], [lobby, calendar]):
                self.screens(*(["home"]*len(frames)))
                read.side_effect = frames
                with self.assertRaises(Unrecognized):
                    self.v.bind()
                self.assertEqual(self.v.capture.call_count, len(frames))
                self.assertEqual(self.v.runner.current["login_probe"], "tap_wait")
                self.assertNotIn("verified", self.lease)
                self.v.phone.login_tap.assert_not_called()
            self.screens("home", "home")
            read.side_effect = [lobby, lobby]
            self.v.bind()
            self.assertTrue(self.lease["verified"])

    def test_login_recovery_does_not_replay_or_advance_after_unknown_or_failed_ack(self):
        self.configure_home_recheck()
        self.v.runner.resume_login = True
        self.lease["login_prompts"] = ["bonus"]
        for cues, reason in ((["bonus"], "repeat"), (["reward", "notice", "unknown"], "unknown"),
                             (["protected"], "protected"), (["ticket", "ticket"], "ack")):
            self.screens(*(["unknown"] * len(cues)))
            with patch("portal.vmos_visit.login_prompt", side_effect=cues), self.assertRaises(Unrecognized):
                self.v.bind()
            self.assertEqual(self.v.runner.current["login_probe"], reason)
        self.v.phone.login_tap.assert_called_once()
        self.assertNotIn("verified", self.lease)
        self.v.phone.act.assert_not_called()
        self.decide.assert_not_called()

    def test_login_recovery_stops_on_a_visible_different_name_or_open_keyboard(self):
        self.configure_home_recheck()
        self.v.runner.resume_login = True
        self.screens("unknown")
        frame = self.v.capture()
        frame.image[43:63, 18:126] = 255-synthetic_identity().label[:, :, None]
        self.v.capture = Mock(return_value=frame)
        for keyboard, reason in ((b"mInputShown=false", "identity"), (b"mInputShown=true", "keyboard")):
            self.v.phone.cmd.return_value = keyboard
            with self.assertRaises(Unrecognized):
                self.v.bind()
            self.assertEqual(self.v.runner.current["login_probe"], reason)
        self.v.phone.login_tap.assert_not_called()

    def test_login_bonus_needs_day_and_header_and_exact_control_in_place(self):
        image = np.zeros((1200, 540, 3), np.uint8)
        header = dict(text="ログインボーナス", x=100, y=154, w=220, h=36, confidence=.98)
        day = dict(header, text="3日目", y=226)
        tap = dict(header, text="TAP SCREEN", x=315, y=720, w=170, h=20)
        rows = [header, day]
        with (patch("portal.vmos_panels.login_rows", return_value=rows),
              patch("portal.vmos_panels.seen", return_value=False) as seen,
              patch("portal.vmos_panels.same", return_value=False),
              patch("portal.vmos_panels.line", return_value="TAPS") as line):
            self.assertEqual(login_prompt(image), "tap_wait")
            line.return_value = "TAPSCREEN!"
            self.assertEqual(login_prompt(image), "bonus")
            line.return_value = ""
            rows.append(tap)
            self.assertEqual(login_prompt(image), "bonus")
            rows[:] = [dict(header, text="ログイン3日目"), dict(day, text="ボーナスをプレゼント"), tap]
            self.assertEqual(login_prompt(image), "bonus")
            rows[1] = dict(rows[1], y=140)
            self.assertEqual(login_prompt(image), "calendar")
            rows[:] = [header, day, tap]
            rows.append(dict(tap, y=555))
            self.assertEqual(login_prompt(image), "ambiguous")
            rows[:] = [day, tap]
            self.assertEqual(login_prompt(image), "calendar")
            rows[:] = [header, tap]
            self.assertEqual(login_prompt(image), "calendar")
            for text, reason in (("支払", "spend"), ("ガチャ", "draw"), ("選択", "choice"), ("利用規約", "choice"),
                                 ("機種変更", "credentials"), ("消費", "spend"), ("ダウンロード", "choice"),
                                 ("別の端末", "session"), ("アカウント", "account"), ("$", "currency"),
                                 ("選択$","protected")):
                rows[:] = [header, day, tap, dict(day, text=text)]
                self.assertEqual(login_prompt(image), reason)
            for y in (45, 410):
                rows[:] = [header, day, tap, dict(day, text="＠", y=y)]
                checks = {}
                self.assertEqual(login_prompt(image, checks=checks), "at_mark")
                self.assertTrue(checks.keys() <= LOGIN_CHECKS and all(type(v) is bool for v in checks.values()))
                self.assertTrue(checks["at_isolated"] and checks["at_single"] and checks["tap_exact"])
                self.assertTrue(checks["header"] and checks["day"])
                self.assertNotIn("tap_crop", checks)
                self.assertEqual(checks["at_body"], y == 410)
                self.assertEqual(checks["at_hud"], y == 45)
            seen.side_effect = lambda _, k: k == "notice"
            rows[:] = [header, day, tap]
            self.assertEqual(login_prompt(image), "ambiguous")
            rows[:] = [dict(day, text="お知らせ")]
            self.assertEqual(login_prompt(image), "notice")
            rows[:] = [dict(day, text="表示しない")]
            self.assertEqual(login_prompt(image), "unknown")

    def test_login_claim_requires_unique_template_and_whole_control_with_no_conflicting_read(self):
        image = np.zeros((1200, 540, 3), np.uint8)
        rows = [dict(x=60, y=435, w=300, h=80, text="表示", confidence=.94)]
        hits = set()
        checks = {}
        with (patch("portal.vmos_panels.login_rows", return_value=rows),
              patch("portal.vmos_panels.seen", side_effect=lambda _, k: k in hits),
              patch("portal.vmos_panels.same", return_value=False),
              patch("portal.vmos_panels.line") as read):
            self.assertEqual(login_prompt(image), "unknown")
            hits.add("notice")
            self.assertEqual(login_prompt(image), "unknown")
            hits.add("reward")
            self.assertEqual(login_prompt(image), "ambiguous")
            hits.remove("notice")
            rows[0]["text"] = "購入"
            self.assertEqual(login_prompt(image), "spend")
            read.assert_not_called()
            rows[0]["text"] = "表示"
            for kind in ("reward", "ticket"):
                hits.clear()
                hits.add(kind)
                read.side_effect = ["", "受け取る!"]
                self.assertEqual(login_prompt(image, checks=checks), kind)
                self.assertTrue(checks["claim_exact"] and checks["claim_panel"])
                self.assertTrue(checks.keys() <= LOGIN_CHECKS)
                for other, reason in (("購入", "spend"), ("受け取らない", "protected"), ("条件", "protected"),
                                      ("キャンセル", "choice"), ("ログインID", "protected")):
                    read.side_effect = ["受け取る", other]
                    self.assertEqual(login_prompt(image), reason)
                for word in ("受け取る場合", "無料", "OK", "報酬", ""):
                    read.side_effect = [word, ""]
                    self.assertEqual(login_prompt(image), "unknown")
            rows.clear()
            read.reset_mock()
            self.assertEqual(login_prompt(image, after_bonus=True), "unknown")
            hits.clear()
            hits.add("reward")
            self.assertEqual(login_prompt(image), "unknown")
            read.assert_not_called()
            for title, reason in (("ログインボーナス", "reward"), ("ボーナス", "unknown"), ("購入", "spend")):
                read.side_effect = lambda part, lang: title if part.shape[1] == 390 else "受取る"
                self.assertEqual(login_prompt(image, after_bonus=True, checks=checks), reason)
                self.assertFalse(checks["claim_panel"])
                self.assertEqual(checks["claim_title"], reason == "reward")

    def test_login_reward_recognizes_both_ink_regions_only_after_bonus_and_keeps_all_vetoes(self):
        from .vmos_panels import _reward_control

        image = np.zeros((1200, 540, 3), np.uint8)
        image[433:461, 160:384:5] = 220
        image[779:823, 176:350:4] = 220
        reference = _reward_control(image)
        rows = [dict(x=60, y=435, w=300, h=80, text="表示", confidence=.94)]
        hits, checks = {"reward"}, {}
        with (patch("portal.vmos_panels.login_rows", return_value=rows),
              patch("portal.vmos_panels.rectangles", return_value=[]),
              patch("portal.vmos_panels.seen", side_effect=lambda _, k: k in hits),
              patch("portal.vmos_panels.same", return_value=False),
              patch("portal.vmos_panels._REWARD_CONTROL", reference),
              patch("portal.vmos_panels.line", return_value="") as read):
            self.assertEqual(login_prompt(image, checks=checks), "unknown")
            self.assertFalse(checks["claim_reference"])
            image[420, 80] = 160
            self.assertEqual(login_prompt(image, after_bonus=True, checks=checks), "reward")
            self.assertTrue(checks["claim_reference"])
            self.assertFalse(checks["claim_exact"])
            for y, x in ((435, 160), (790, 176)):
                other = image.copy()
                other[y, x] = 0
                self.assertEqual(login_prompt(other, after_bonus=True, checks=checks), "unknown")
                self.assertFalse(checks["claim_reference"])
            for width in (390, 235):
                read.side_effect = lambda part, lang: "購入" if part.shape[1] == width else ""
                self.assertEqual(login_prompt(image, after_bonus=True), "spend")
            read.side_effect = None
            hits.add("ticket")
            self.assertEqual(login_prompt(image, after_bonus=True), "ambiguous")
            hits.remove("reward")
            self.assertEqual(login_prompt(image, after_bonus=True), "unknown")
            hits.clear()
            self.assertEqual(login_prompt(image, after_bonus=True), "unknown")
            hits.add("reward")
            rows[0]["text"] = "購入"
            self.assertEqual(login_prompt(image, after_bonus=True), "spend")

    def test_login_ticket_variable_contents_need_fixed_layout_and_verified_claim(self):
        from .vmos_panels import BOXES, crop, feature, seen, ticket_layout

        full = np.zeros((1200, 540, 3), np.uint8)
        boxes = BOXES["ticket"]
        for box in boxes:
            crop(full, box)[:] = 90
        crop(full, boxes[4])[:, ::4] = 180
        ref = [feature(crop(full, box)) for box in boxes]
        control = sha256(cv.inRange(crop(full, boxes[4]), (180,)*3, (255,)*3).tobytes()).hexdigest()
        row = dict(x=90, y=461, w=345, h=48, text="報酬", confidence=.94)
        rows, checks, hits = [row], {}, set()
        opts = dict(home=True, checks=checks)

        def detect(frame, key):
            return seen(frame, key) if key == "ticket" else key in hits

        with (patch("portal.vmos_panels.patterns", return_value=dict(ticket=ref, bonus=ref[:3])),
              patch("portal.vmos_panels.seen", side_effect=detect),
              patch("portal.vmos_panels.rectangles", return_value=[]),
              patch("portal.vmos_panels._login_tap_visible", return_value=False),
              patch("portal.vmos_panels.login_rows", return_value=rows),
              patch("portal.vmos_panels._TICKET_CONTROL", control),
              patch("portal.vmos_panels.line", return_value="") as read):
            self.assertTrue(seen(full, "ticket"))
            self.assertEqual(login_prompt(full, **opts), "ticket")
            for index, word in ((3, "報酬"), (2, "表示")):
                im = full.copy()
                crop(im, boxes[index])[:] = 70
                if index == 2:
                    crop(im, boxes[3])[:] = 90
                row["text"] = word
                self.assertFalse(seen(im, "ticket"))
                self.assertTrue(ticket_layout(im))
                self.assertEqual(login_prompt(im, **opts), "unknown")
                read.side_effect = ["", "受け取る"] if index == 3 else ["受け取る", ""]
                self.assertEqual(login_prompt(im, **opts), "ticket")
                self.assertTrue(checks["claim_panel"] and checks["claim_exact"])
                read.side_effect = None
            for word in ("受取る", "受け取り", "受け取る場合"):
                read.return_value = word
                self.assertEqual(login_prompt(im, **opts), "unknown")
            read.return_value = ""
            for index in (0, 1, 4):
                other = im.copy()
                crop(other, boxes[index])[:] = 0
                self.assertFalse(ticket_layout(other))
                self.assertNotEqual(login_prompt(other, after_bonus=True), "ticket")
            read.side_effect = ["受け取る", "受け取らない"]
            self.assertEqual(login_prompt(im, **opts), "protected")
            read.side_effect = None
            opts["after_bonus"] = True
            for key in ("reward", "notice", "reward_ack", "reminder", "milestone"):
                hits.add(key)
                self.assertEqual(login_prompt(im, **opts), "ambiguous")
                hits.clear()
            row["text"] = "3日目"
            self.assertIn(login_prompt(im, **opts), ("ambiguous", "calendar"))
            for word in ("OK", "受け取る"):
                row["text"] = word
                self.assertEqual(login_prompt(im, **opts), "ambiguous")
            row["text"] = "購入"
            self.assertEqual(login_prompt(im, **opts), "spend")
            rows.clear()
            read.return_value = "受け取る"
            self.assertEqual(login_prompt(im, home=True), "unknown")
            read.return_value = ""
            crop(im, boxes[0])[0, 0] = 180
            crop(im, boxes[4])[0, 1] = 179
            self.assertEqual(login_prompt(im, **opts), "ticket")
            self.assertTrue(checks["claim_reference"])
            self.assertFalse(checks["claim_panel"] or checks["claim_exact"])
            read.return_value = "購入"
            self.assertEqual(login_prompt(im, **opts), "spend")
            read.return_value = ""
            crop(im, boxes[4])[0, 1] = 180
            self.assertTrue(ticket_layout(im))
            self.assertEqual(login_prompt(im, **opts), "unknown")
            self.assertFalse(checks["claim_reference"])

    def test_login_info_requires_four_edges_public_contents_and_exact_close_without_conflicts(self):
        from .vmos_panels import BOXES, BUTTONS, crop, feature, info_layout, seen

        im = np.zeros((1200, 540, 3), np.uint8)
        im[[480, 756], 130:410] = 26
        im[514:687, [73, 461]] = 26
        boxes = BOXES["login_info"]
        for i, box in enumerate(boxes[:3]):
            crop(im, box)[:] = 60 + 30*i
        button = crop(im, boxes[3])
        button[:] = 144
        button[:, ::4] = 145
        control = sha256(cv.inRange(button, (145,)*3, (255,)*3).tobytes()).hexdigest()
        ref = [feature(crop(im, box)) for box in boxes]
        templates = dict(login_info=ref, notice=ref[-3:], bonus=ref[:3])
        close = dict(x=434, y=469, w=20, h=20, text="×", confidence=.95)
        rows, hits = [], set()

        def detect(frame, key):
            return seen(frame, key) if key == "login_info" else key in hits

        def blocked(frame):
            self.assertNotIn(login_prompt(frame, home=True), ("home", "login_info", *BUTTONS))

        with (patch("portal.vmos_panels.patterns", return_value=templates),
              patch("portal.vmos_panels._INFO_CONTROL", control),
              patch("portal.vmos_panels.rectangles", return_value=[]),
              patch("portal.vmos_panels.seen", side_effect=detect),
              patch("portal.vmos_panels.ticket_layout", return_value=False),
              patch("portal.vmos_panels._login_tap_visible", return_value=False),
              patch("portal.vmos_panels.login_rows", return_value=rows)):
            for edge in (im[480, 130:410], im[756, 130:410], im[514:687, 73], im[514:687, 461]):
                n = len(edge)//20
                edge[:n] = 25
                self.assertTrue(info_layout(im))
                edge[n] = 25
                self.assertFalse(info_layout(im))
                edge[:] = 26
            templates["notice"][-1] = ref[0]
            self.assertFalse(info_layout(im))
            templates["notice"][-1] = ref[-1]
            self.assertEqual(login_prompt(im, home=True), "login_info")
            for box in boxes[:3]:
                other = im.copy()
                crop(other, box)[:] = 0
                self.assertTrue(info_layout(other))
                self.assertFalse(seen(other, "login_info"))
                blocked(other)
            other = im.copy()
            crop(other, boxes[3])[0, 1] = 145
            self.assertTrue(info_layout(other) and seen(other, "login_info"))
            blocked(other)
            crop(other, boxes[3])[:] = 0
            self.assertFalse(info_layout(other))
            for key in ("reward_ack", "bonus", "reward", "ticket", "notice", "reminder", "milestone"):
                hits.add(key)
                blocked(im)
                hits.clear()
            rows.append(close)
            self.assertEqual(login_prompt(im, home=True), "login_info")
            for word in ("3日目", "OK", "×", "申請", "招待", "購入"):
                rows[:] = [close, dict(close, x=146, y=612, text=word)]
                blocked(im)
            rows[:] = [dict(close, y=25, text="消費")]
            self.assertEqual(login_prompt(im, home=True), "spend")

    def test_gift_notice_requires_both_public_regions_prior_reward_and_no_conflicting_controls(self):
        from .vmos_panels import BOXES, _gift_control, _ink_profile, crop, feature, patterns, same, seen

        im = np.zeros((1200, 540, 3), np.uint8)
        im[515:555, 108:408:5] = 230
        im[580:602, 249:291:4] = 228
        box, button = BOXES["reward_ack"]
        message = crop(im, box)
        ref = dict(visual=feature(message), ink=_ink_profile(message, 220).tolist(), control=_gift_control(im))
        heading = dict(x=125, y=424, w=290, h=32, text="ログインボーナス", confidence=.92)
        gift = dict(heading, y=529, text="プレゼントから受け取ってね")
        control = dict(heading, x=250, w=40, y=574, text="OK")
        rows, checks, conflicts = [heading, gift, control], {}, set()

        def detect(frame, key):
            return seen(frame, key) if key == "reward_ack" else key in conflicts

        with (patch("portal.vmos_panels.patterns", return_value=dict(patterns(), reward_ack=ref)),
              patch("portal.vmos_panels.login_rows", return_value=rows),
              patch("portal.vmos_panels.seen", side_effect=detect),
              patch("portal.vmos_panels.rectangles", return_value=[]),
              patch("portal.vmos_panels._login_tap_visible", return_value=False) as tap):
            self.assertEqual(login_prompt(im, home=True), "unknown")
            opts = dict(after_reward=True, checks=checks)
            self.assertEqual(login_prompt(im, **opts), "reward_ack")
            self.assertTrue(checks["gift_notice"] and checks.keys() <= LOGIN_CHECKS)
            self.assertEqual(sum(ref["ink"]), 4800)
            for changed, allowed in ((4, True), (24, True), (25, False)):
                other = im.copy()
                other[520:520+changed, 108] = 0
                self.assertTrue(same(feature(crop(other, box)), ref["visual"]))
                self.assertEqual(login_prompt(other, **opts), "reward_ack" if allowed else "calendar")
                self.assertIs(checks["gift_notice"], allowed)
            shifted = im.copy()
            region = crop(shifted, box)
            region[region == 0] = 60
            self.assertEqual(_ink_profile(region, 220).tolist(), ref["ink"])
            self.assertFalse(same(feature(region), ref["visual"]))
            changed_button = im.copy()
            changed_button[590, 249] = 0
            blank_message, blank_button = im.copy(), im.copy()
            crop(blank_message, box)[:] = 0
            crop(blank_button, button)[:] = 0
            for other in (changed_button, shifted, blank_message, blank_button, np.zeros_like(im)):
                self.assertEqual(login_prompt(other, **opts), "calendar")
                self.assertFalse(checks["gift_notice"])
            for key in ("ticket", "reminder", "milestone", "notice", "reward"):
                conflicts.add(key)
                self.assertEqual(login_prompt(im, **opts), "ambiguous")
                conflicts.clear()
            tap.return_value = True
            self.assertEqual(login_prompt(im, **opts), "calendar")
            tap.return_value = False
            for word, reason in (("消費", "spend"), ("ガチャ", "draw"), ("キャンセル", "choice"),
                                 ("OK", "ambiguous"), ("3日目", "ambiguous"), ("TAP SCREEN", "ambiguous")):
                rows[:] = [heading, gift, control, dict(control, text=word)]
                self.assertEqual(login_prompt(im, **opts), reason)
            rows[:] = [heading, gift, dict(control, x=88)]
            self.assertEqual(login_prompt(im, **opts), "ambiguous")
            rows[:] = [control]
            self.assertEqual(login_prompt(im, home=True, **opts), "unknown")

    def test_calendar_crop_requires_the_day_anchor_and_keeps_both_risk_checks(self):
        image = np.zeros((1200, 540, 3), np.uint8)
        day = dict(x=60, y=435, w=300, h=80, text="ログイン3日目", confidence=.94)
        gift = dict(day, y=875, text="ボーナスをプレゼント")
        local = [day, gift]
        full = []
        with (patch("portal.vmos_panels.login_rows", side_effect=lambda im, **kw: full if im.shape == image.shape else local) as read,
              patch("portal.vmos_panels.seen", return_value=False),
              patch("portal.vmos_panels.ticket_layout", return_value=False),
              patch("portal.vmos_panels.same", return_value=False) as anchor,
              patch("portal.vmos_panels.line", return_value="TAPSCREEN") as line):
            self.assertEqual(login_prompt(image), "unknown")
            read.assert_called_once()
            read.reset_mock()
            anchor.return_value = True
            checks = {}
            self.assertEqual(login_prompt(image, checks=checks), "bonus")
            self.assertEqual([c.args[0].shape for c in read.call_args_list], [(1200, 540, 3), (284, 480, 3)])
            self.assertTrue(checks["crop_match"] and checks["tap_crop"])
            self.assertFalse(checks["header"] or checks["crop_risk"])
            line.return_value = "TAP"
            self.assertEqual(login_prompt(image), "tap_wait")
            line.return_value = "TAPSCREEN"
            for altered in (dict(gift, y=510), dict(gift, confidence=.49), dict(gift, text="プレゼント")):
                local[1] = altered
                self.assertEqual(login_prompt(image), "calendar")
            local[1] = gift
            local.append(dict(day, text="購入"))
            checks = {}
            self.assertEqual(login_prompt(image, checks=checks), "spend")
            self.assertTrue(checks["crop_risk"] and checks["crop_match"])
            full.append(dict(day, text="@"))
            self.assertEqual(login_prompt(image), "protected")
            local.pop()
            for y, zone in ((230, "at_template"), (500, "at_day"), (620, "at_gift"), (720, "at_tap"), (800, "at_other")):
                x = 340 if zone == "at_tap" else 190
                full[:] = [dict(day, text="@", x=x, y=y, w=15, h=15, single_word=True, words_complete=True,
                               coin_mark_box=(x, y, 15, 15))]
                checks = {}
                self.assertEqual(login_prompt(image, checks=checks), "at_mark")
                self.assertTrue(checks["at_word"] and checks[zone] and checks["at_flat"])
                self.assertTrue(checks["crop_match"] and checks["tap_crop"])
                self.assertTrue(checks.keys() <= LOGIN_CHECKS and all(type(v) is bool for v in checks.values()))
            image[799, 189, 0] = 1
            self.assertEqual(login_prompt(image, checks=checks), "at_mark")
            self.assertFalse(checks["at_flat"])
            full[0]["words_complete"] = False
            checks = {}
            self.assertEqual(login_prompt(image, checks=checks), "at_mark")
            self.assertFalse(checks["at_word"])
            self.assertNotIn("at_flat", checks)

    def calendar_receipt(self):
        self.configure_home_recheck()
        self.v.runner.resume_login = True
        self.screens("unknown", "unknown", "unknown", "home", "home")
        capture = self.v.capture

        def owned():
            frame = capture()
            if self.names[frame.image[0, 0, 0]] == "unknown":
                frame.image[114:680, 25:515] = 0
            frame.image[43:63, 18:126] = self.v.identity.label[:, :, None]
            return frame

        self.v.capture = Mock(side_effect=owned)
        nonce = "00000000-0000-4000-8000-000000000004"
        hud = np.zeros((100, 540, 3), np.uint8)
        hud[43:63, 18:126] = self.v.identity.label[:, :, None]
        digest = sha256(b"dorapo-calendar-v2\0" + nonce.encode() + b"\0" + bytes(566*490*3)
                        + hud[:40, :108].tobytes() + hud[:40, 144:].tobytes() + hud[40:].tobytes()).hexdigest()
        self.v.rental.operator_calendar = (nonce, digest)
        self.enterContext(patch("portal.vmos_panels.same", side_effect=lambda feature, _: feature[0] == 0))
        self.enterContext(patch("portal.vmos_panels.seen", return_value=False))
        taps = self.enterContext(patch("portal.vmos_panels._login_tap_visible", return_value=True))
        rows = [dict(x=24, y=45, w=58, h=16, text="役@名", words_complete=True, confidence=.9)]
        local = []
        self.enterContext(patch("portal.vmos_panels.login_rows", side_effect=lambda im, **kw:
                                local if im.shape[1] == 480 else rows if im[0, 0, 0] == 0 else []))
        return rows, local, taps

    def test_only_attested_calendar_uses_the_native_tap_glyph_strip(self):
        from .vmos_panels import _login_tap_visible

        _, _, taps = self.calendar_receipt()
        taps.side_effect = _login_tap_visible
        image = self.v.capture().image
        image[715:746, 305:489:2] = (12, 48, 69)
        image[715:746, 306:489:2] = (120, 177, 200)
        strip = cv.cvtColor(image[715:746, 305:489], cv.COLOR_BGR2GRAY)
        options = dict(receipt=self.v.rental.operator_calendar, identity=self.v.identity)
        with patch("portal.vmos_panels.line", side_effect=["TAP", "TAP!SCREEN!"]) as read:
            self.assertEqual(login_prompt(image, **options), "bonus")
            first, second = read.call_args_list
            self.assertEqual((first.args[1], second.args[1]), ("eng", "eng"))
            np.testing.assert_array_equal(first.args[0], 255-strip)
            np.testing.assert_array_equal(second.args[0], np.where(strip < 100, 255, 0))
        with patch("portal.vmos_panels.line", return_value="tapSCREEN") as read:
            self.assertEqual(login_prompt(image, **options), "bonus")
            read.assert_called_once()
        with patch("portal.vmos_panels.line", side_effect=["TAPSCREEN?", "TAPSCREENTAPSCREEN"]):
            self.assertEqual(login_prompt(image, **options), "tap_wait")
        with patch("portal.vmos_panels.line", return_value="") as read:
            self.assertFalse(_login_tap_visible(image))
            first, second = read.call_args_list
            region = image[680:759, 288:522]
            np.testing.assert_array_equal(first.args[0], cv.cvtColor(region, cv.COLOR_BGR2GRAY))
            np.testing.assert_array_equal(second.args[0], 255-cv.inRange(region, (145,)*3, (255,)*3))

    def test_calendar_receipt_requires_two_matching_visible_prompts_and_only_taps_bonus(self):
        _, _, taps = self.calendar_receipt()
        taps.side_effect = [False, True, True, False, False]
        self.v.phone.login_tap.return_value = {"seq": 4}
        self.v.bind()
        self.v.phone.login_tap.assert_called_once()
        call = self.v.phone.login_tap.call_args
        self.assertEqual((call.args, call.kwargs["frame"].seq), (("bonus",), 3))
        self.assertTrue(self.lease["verified"])
        checks = self.v.runner.current["login_checks"]
        self.assertTrue(checks["tap_seen"] and checks["tap_pair"])
        self.v.phone.act.assert_not_called()
        self.decide.assert_not_called()

    def timed_calendar(self, timings, *, gauge=True):
        self.calendar_receipt()
        capture = self.v.capture
        durations = iter(timings)
        now = [time.monotonic()]
        self.enterContext(patch("portal.vmos_visit.time", monotonic=lambda: now[0]))

        def frame():
            f = capture()
            f.captured = now[0]
            if self.v.phone.login_tap.called:
                f.image[0, 0, 0] = 120
            return f

        def prompt(image, *, checks, receipt, **kw):
            if not receipt:
                return "home"
            now[0] += next(durations)
            checks.update(tap_crop=True, gauge_match=gauge, calendar_match=True)
            return "bonus"

        def submit(kind, *, frame, before_input):
            before_input()
            self.inputs.append(frame.seq)
            return {"seq": frame.seq+1}

        self.v.capture = Mock(side_effect=frame)
        self.enterContext(patch("portal.vmos_visit.login_prompt", side_effect=prompt))
        self.v.phone.login_tap.side_effect = submit
        return now

    def test_calendar_checks_each_frame_and_rechecks_the_last_before_input(self):
        self.timed_calendar([5, 5])
        self.v._resume_login()
        self.assertEqual(self.inputs, [2])
        self.assertTrue(self.v.runner.current["login_checks"]["tap_pair_over_8s"])

    def test_old_receipt_still_rejects_a_pair_older_than_eight_seconds(self):
        self.timed_calendar([5, 5], gauge=False)
        with self.assertRaises(Unrecognized):
            self.v._resume_login()
        self.v.phone.login_tap.assert_not_called()

    def test_calendar_discards_expired_frame_before_forming_a_new_pair(self):
        self.timed_calendar([9, 4, 4])
        self.v._resume_login()
        self.assertEqual(self.inputs, [3])
        self.assertTrue(self.v.runner.current["login_checks"]["tap_frame_expired"])

    def test_calendar_discards_the_first_frame_if_the_next_capture_started_too_late(self):
        now = self.timed_calendar([4, 4, 4])
        capture = self.v.capture

        def delayed():
            if capture.call_count == 1:
                now[0] += 5
            return capture()

        self.v.capture = Mock(side_effect=delayed)
        self.v._resume_login()
        self.assertEqual(self.inputs, [3])
        self.assertTrue(self.v.runner.current["login_checks"]["tap_gap_expired"])

    def test_calendar_never_retries_after_a_slow_lease_write(self):
        now = self.timed_calendar([5, 5])

        def submit(kind, *, frame, before_input):
            before_input()
            self.lease["login_prompts"] = [kind]
            now[0] += 4
            before_input()
            self.inputs.append(frame.seq)

        self.v.phone.login_tap.side_effect = submit
        with self.assertRaises(StaleTap):
            self.v._resume_login()
        self.assertEqual(self.lease["login_prompts"], ["bonus"])
        self.v.phone.login_tap.assert_called_once()
        self.assertEqual(self.inputs, [])

    def test_login_reader_keeps_the_locked_foreground_check_on_every_native_capture(self):
        from .vmos_runtime import _LoginReader

        self.configure_home_recheck()
        phone = V08("offline", "test")
        phone.size = (720, 1600)
        self.v.phone = _LoginReader(phone, self.v.rental)
        self.v.capture = Mock(side_effect=AssertionError("duplicate foreground call"))
        phone.pin = Mock()
        phone.foreground = Mock(return_value=PACKAGE)
        phone.image = Mock(return_value=np.zeros((1600, 720, 3), np.uint8))
        phone.cmd = Mock(return_value=b"mInputShown=false")
        self.names = {0: "unknown"}
        with (patch("portal.vmos_visit.login_prompt", return_value="unknown"),
              patch("portal.vmos_visit.login_identity_changed", return_value=False),
              self.assertRaises(Unrecognized)):
            self.v._resume_login()
        phone.pin.assert_called_once()
        phone.foreground.assert_called_once()
        phone.image.assert_called_once()
        self.assertEqual(self.v.sequence, 1)
        phone.foreground.return_value = "other"
        with self.assertRaises(RuntimeError):
            self.v._resume_login()
        phone.image.assert_called_once()

    def test_calendar_blink_clears_the_visible_pair(self):
        _, _, taps = self.calendar_receipt()
        taps.side_effect = [True, False, True]
        with self.assertRaises(Unrecognized):
            self.v._resume_login()
        self.v.phone.login_tap.assert_not_called()
        self.assertEqual(self.v.runner.current["login_probe"], "calendar_mismatch")
        self.assertTrue(self.v.runner.current["login_checks"]["tap_seen"])
        self.assertFalse(self.v.runner.current["login_checks"]["tap_pair"])

    def test_calendar_dark_wait_times_out_without_reading_or_sending(self):
        _, _, taps = self.calendar_receipt()
        taps.return_value = False
        def clock():
            return time.monotonic() + (121 if self.v.pause.call_count >= 3 else 0)

        with (patch("portal.vmos_visit.time", monotonic=clock), patch("portal.vmos_panels.login_rows") as read,
              self.assertRaises(Unrecognized)):
            self.v._resume_login()
        self.assertEqual(self.v.runner.current["login_probe"], "timeout")
        self.assertFalse(self.v.runner.current["login_checks"]["tap_seen"])
        read.assert_not_called()
        self.v.phone.login_tap.assert_not_called()

    def test_calendar_bright_frame_still_rejects_contact_and_incomplete_word(self):
        rows, _, taps = self.calendar_receipt()
        rows[0].update(text="a@b", words_complete=False)
        taps.side_effect = [False, True]
        with self.assertRaises(Unrecognized):
            self.v._resume_login()
        self.assertEqual(self.v.runner.current["login_probe"], "at_mark")
        self.assertTrue(self.v.runner.current["login_checks"]["tap_seen"])
        self.v.phone.login_tap.assert_not_called()

    def test_calendar_rejected_mark_only_rereads_its_attested_region(self):
        rows, _, _ = self.calendar_receipt()
        image = self.v.capture().image
        checks = {}
        options = dict(receipt=self.v.rental.operator_calendar, identity=self.v.identity, checks=checks)
        regions = []

        def read(im, **kw):
            if im.shape == image.shape:
                return rows
            if im.shape[1] == 480:
                return []
            regions.append((im, kw))
            if isinstance(result, Exception):
                raise result
            return result

        with patch("portal.vmos_panels.login_rows", side_effect=read):
            self.assertEqual(login_prompt(image, **options), "bonus")
            rows[0].update(x=30, y=30, text="a@b")
            self.assertEqual(login_prompt(image, **options), "at_mark")
            self.assertFalse(regions)
            for x, y, region in ((50, 10, image[:40, :108]), (144, 12, image[:40, 144:]), (110, 40, image[40:100])):
                rows[0].update(x=x, y=y, words_complete=False)
                result = [dict(text="役@名", words_complete=True)]
                self.assertEqual(login_prompt(image, **options), "at_mark")
                self.assertEqual(len(regions), 1)
                actual, kwargs = regions.pop()
                self.assertEqual(kwargs, dict(mark_words=True, calendar_bounds=True))
                np.testing.assert_array_equal(actual, region)
                self.assertTrue(checks["at_contact"] and checks["at_row_contact"] and checks["at_region_mark"])
                self.assertTrue(checks["at_region_complete"])
                self.assertFalse(checks["at_complete"] or checks["at_region_contact"])
                self.assertTrue(checks.keys() <= LOGIN_CHECKS and all(type(v) is bool for v in checks.values()))
            rows[0].update(text="a@")
            rows.append(dict(rows[0], text="b"))
            result = [dict(text="a@b", words_complete=False)]
            self.assertEqual(login_prompt(image, **options), "at_mark")
            self.assertTrue(checks["at_contact"] and checks["at_region_contact"])
            self.assertFalse(checks["at_row_contact"] or checks["at_region_complete"])
            result = [dict(text="名")]
            self.assertEqual(login_prompt(image, **options), "at_mark")
            self.assertFalse(checks["at_region_mark"] or checks["at_region_contact"])
            self.assertNotIn("at_region_complete", checks)
            for result in ([], [dict(text=" ")], Unrecognized("private")):
                self.assertEqual(login_prompt(image, **options), "at_mark")
                self.assertFalse(any(k.startswith("at_region_") for k in checks))

    def split_hud(self, *, known=False):
        rows, local, _ = self.calendar_receipt()
        if not known:
            self.enterContext(patch("portal.vmos_panels._known_calendar_field", return_value=False))
        rows[0].update(text="5@", words_complete=False, _row_raw=(48, 90, 164, 122, 1080, 2400),
                       _at_raw=(130, 90, 164, 122, 1080, 2400))
        rows.append(dict(x=72, y=195, w=40, h=20, text="7", confidence=.9,
                         _row_raw=(144, 390, 224, 430, 1080, 2400)))
        region = [dict(text="5@", words_complete=False, _row_raw=(48, 10, 164, 42, 1080, 120),
                       _at_raw=(130, 10, 164, 42, 1080, 120))]
        def read(im, **kw):
            if im.shape[:2] == (60, 540):
                return region
            return local if im.shape[1] == 480 else rows
        self.enterContext(patch("portal.vmos_panels.login_rows", side_effect=read))
        return rows, region

    def test_calendar_resolves_only_spatially_separate_contact_fragments(self):
        rows, region = self.split_hud()
        image = self.v.capture().image
        checks = {}
        options = dict(receipt=self.v.rental.operator_calendar, identity=self.v.identity, checks=checks)
        self.assertEqual(login_prompt(image), "at_mark")
        self.assertEqual(login_prompt(image, **options), "bonus")
        self.assertTrue(all(checks[k] for k in ("at_contact", "at_separated", "at_bounded",
                                                "at_region_bounded", "at_aligned", "at_region_clear")))
        self.assertTrue(checks.keys() <= LOGIN_CHECKS and all(type(v) is bool for v in checks.values()))
        mark, part = rows
        other = region[0]
        for change in (dict(_row_raw=None), dict(_at_raw=None), dict(text="5@7"),
                       dict(_row_raw=(48, 79, 164, 122, 1080, 2400))):
            rows[0] = dict(mark, **change)
            self.assertNotEqual(login_prompt(image, **options), "bonus")
        rows[0] = mark
        for raw in (None, (166, 90, 230, 122, 1080, 2400), (122, 126, 200, 156, 1080, 2400)):
            rows[1] = dict(part, _row_raw=raw)
            self.assertEqual(login_prompt(image, **options), "at_mark")
        rows[1] = part
        for change in (dict(text="5@7"), dict(text="購入5@"), dict(text="5@@"), dict(text="購@入"),
                       dict(_row_raw=None), dict(_at_raw=None), dict(_at_raw=(50, 10, 80, 42, 1080, 120))):
            region[0] = dict(other, **change)
            self.assertEqual(login_prompt(image, **options), "at_mark")
        region[:] = [other, dict(other, text="7")]
        self.assertEqual(login_prompt(image, **options), "at_mark")
        region.insert(1, dict(other, text="別", _row_raw=(900, 80, 1020, 110, 1080, 120)))
        self.assertEqual(login_prompt(image, **options), "at_mark")
        self.assertFalse(checks["at_separated"])

    def test_calendar_second_frame_must_independently_resolve_the_contact(self):
        _, region = self.split_hud()
        self.v.pause.side_effect = lambda _: region.clear()
        with self.assertRaises(Unrecognized):
            self.v._resume_login()
        self.assertEqual(self.v.runner.current["login_probe"], "at_mark")
        self.assertFalse(self.v.runner.current["login_checks"]["tap_pair"])
        self.v.phone.login_tap.assert_not_called()

    def test_calendar_extent_only_excludes_distant_rows_and_direction_requires_same_baseline(self):
        rows, region = self.split_hud()
        image = self.v.capture().image
        checks = {}
        options = dict(receipt=self.v.rental.operator_calendar, identity=self.v.identity, checks=checks)
        part = rows[1]
        rows[1] = dict(part, _row_raw=None, _extent_raw=part["_row_raw"])
        self.assertEqual(login_prompt(image, **options), "bonus")
        left = (4, 90, 46, 122, 1080, 2400)
        rows[1]["_extent_raw"] = left
        self.assertEqual(login_prompt(image, **options), "at_mark")
        self.assertTrue(checks["at_full_near"] and checks["at_region_separated"])
        rows[1] = dict(part, _row_raw=left)
        self.assertEqual(login_prompt(image, **options), "bonus")
        for raw in ((4, 70, 46, 102, 1080, 2400), (4, 90, 52, 122, 1080, 2400), None):
            rows[1] = dict(part, _row_raw=raw)
            self.assertEqual(login_prompt(image, **options), "at_mark")
            self.assertIs(checks["at_full_missing"], raw is None)
        rows[1] = part
        region[0]["text"] = "@"
        self.assertEqual(login_prompt(image, **options), "at_mark")
        self.assertTrue(checks["at_full_separated"] and checks["at_region_isolated"])
        self.assertFalse(checks["at_region_separated"])
        rows[0]["text"] = region[0]["text"] = "@3"
        rows[:] = [dict(part, _row_raw=(165, 90, 185, 122, 1080, 2400)), rows[0]]
        self.assertEqual(login_prompt(image, **options), "bonus")
        rows[0]["_row_raw"] = left
        self.assertEqual(login_prompt(image, **options), "at_mark")

    def test_calendar_tap_ocr_error_is_not_a_dark_frame(self):
        _, _, taps = self.calendar_receipt()
        taps.side_effect = Unrecognized("ocr")
        with self.assertRaises(Unrecognized):
            self.v._resume_login()
        self.assertEqual(self.v.runner.current["login_probe"], "ocr_error")
        self.v.phone.login_tap.assert_not_called()

    def test_calendar_nearby_lines_require_the_original_unchanged_role_field(self):
        from .vmos_panels import _known_calendar_field

        rows, region = self.split_hud(known=True)
        rows[1].update(_row_raw=(166, 90, 230, 122, 1080, 2400))
        region.extend([dict(text="別", _row_raw=(166, 10, 175, 42, 1080, 120)),
                       dict(text="7", _row_raw=(178, 10, 199, 42, 1080, 120))])
        image = self.v.capture().image
        checks = {}
        options = dict(receipt=self.v.rental.operator_calendar, identity=self.v.identity, checks=checks)
        self.assertEqual(login_prompt(image, **options), "bonus")
        self.assertTrue(checks["at_full_near"] and checks["at_region_near"] and checks["at_role_field"])
        self.assertEqual(login_prompt(image, identity=self.v.identity), "at_mark")
        saved = region.pop(1)
        self.assertEqual(login_prompt(image, **options), "at_mark")
        region.insert(1, saved)
        rows[1].pop("_row_raw")
        self.assertEqual(login_prompt(image, **options), "at_mark")
        rows[1].update(_row_raw=(166, 90, 230, 122, 1080, 2400))
        rows[0]["text"] = "a@b"
        self.assertEqual(login_prompt(image, **options), "at_mark")
        rows[0]["text"] = "5@"
        changed = image.copy()
        changed[45:61, 65:82] ^= 255
        self.assertNotEqual(login_prompt(changed, **options), "bonus")
        box = (65, 45, 82, 61)
        self.assertFalse(_known_calendar_field(changed, box, box, self.v.identity, {}))

    def gauge_receipt(self):
        from .vmos_panels import calendar_digest

        rows, region = self.split_hud(known=True)
        rows[0].update(x=140, _row_raw=(280, 90, 396, 122, 1080, 2400),
                       _at_raw=(362, 90, 396, 122, 1080, 2400))
        rows[1].update(x=199, y=45, _row_raw=(398, 90, 462, 122, 1080, 2400))
        region[0].update(_row_raw=(280, 10, 396, 42, 1080, 120), _at_raw=(362, 10, 396, 42, 1080, 120))
        region.extend([dict(text="別", _row_raw=(398, 10, 407, 42, 1080, 120)),
                       dict(text="7", _row_raw=(410, 10, 431, 42, 1080, 120))])
        image = self.v.capture().image
        old = self.v.rental.operator_calendar
        self.v.rental.operator_calendar = (old[0], calendar_digest(image, old[0], gauges=True))
        return rows, region, image, old

    def test_calendar_gauge_requires_current_attestation_and_readable_balance(self):
        rows, region, image, old = self.gauge_receipt()
        checks = {}
        options = dict(identity=self.v.identity, checks=checks)
        receipt = self.v.rental.operator_calendar
        with patch("portal.vmos_hud.read_stats", return_value={"stp": 4, "capacity": 50}) as stats:
            self.assertEqual(login_prompt(image, receipt=old, **options), "at_mark")
            self.assertTrue(checks["calendar_match"] and not checks["gauge_match"])
            self.assertEqual(login_prompt(image, receipt=receipt, **options), "bonus")
            self.assertTrue(all(checks[k] for k in ("at_full_near", "at_region_near", "gauge_match",
                                                     "at_gauge", "gauge_stp", "at_region_clear")))
            self.assertTrue(checks.keys() <= LOGIN_CHECKS and all(type(v) is bool for v in checks.values()))
            changed = image.copy()
            changed[90, 280] ^= 1
            self.assertEqual(login_prompt(changed, receipt=receipt, **options), "calendar_mismatch")
            self.assertEqual(login_prompt(image, receipt=("other", receipt[1]), **options), "calendar_mismatch")
            stats.return_value = {"stp": 51, "capacity": 50}
            self.assertEqual(login_prompt(image, receipt=receipt, **options), "at_mark")
            self.assertFalse(checks["gauge_stp"])
            stats.return_value = {"stp": 4, "capacity": 50}
            for text in ("a@b", "@", "使用する@", "購@入"):
                region[0]["text"] = text
                self.assertNotEqual(login_prompt(image, receipt=receipt, **options), "bonus")
            region[0]["text"] = "5@"
            rows[1].pop("_row_raw")
            self.assertEqual(login_prompt(image, receipt=receipt, **options), "at_mark")

    def test_calendar_gauge_receipt_excludes_clock_pixels_without_clearing_other_marks(self):
        from .vmos_panels import _CALENDAR_HUD, crop

        rows, region, image, _ = self.gauge_receipt()
        nonce, proof = self.v.rental.operator_calendar
        options = dict(receipt=(nonce, proof), identity=self.v.identity)
        prior = sha256(b"dorapo-calendar-v3-gauge\0" + nonce.encode() + b"\0")
        prior.update(image[114:680, 25:515].tobytes())
        for box in _CALENDAR_HUD:
            prior.update(crop(image, box).tobytes())
        prior.update(image[40:100, 137:446].tobytes())
        self.assertEqual(login_prompt(image, identity=self.v.identity, receipt=(nonce, prior.hexdigest())),
                         "calendar_mismatch")
        with patch("portal.vmos_hud.read_stats", return_value={"stp": 4, "capacity": 50}):
            for y, x in ((42, 320), (83, 197), (84, 500), (80, 20), (235, 410), (610, 67), (17, 61)):
                changed = image.copy()
                changed[y, x] ^= 1
                self.assertEqual(login_prompt(changed, **options), "calendar_mismatch")
            image[14:22, 126:138] ^= 1
            image[10:28, 210:220] ^= 1
            self.assertEqual(login_prompt(image, **options), "bonus")
            rows[1]["text"] = "別"
            rows[0]["words_complete"] = True
            self.assertEqual(login_prompt(image, **options), "bonus")
            rows.append(dict(x=190, y=5, w=50, h=22, text="購入", confidence=.9))
            self.assertNotEqual(login_prompt(image, **options), "bonus")
            rows.pop()
            rows[0].update(x=201, y=10, text="役@名")
            self.assertEqual(login_prompt(image, **options), "at_mark")
            rows[0].update(x=24, y=45, _row_raw=(48, 90, 164, 122, 1080, 2400),
                           _at_raw=(130, 90, 164, 122, 1080, 2400))
            region[:] = [dict(text="役@名", words_complete=True, _row_raw=(48, 10, 164, 42, 1080, 120),
                              _at_raw=(130, 10, 164, 42, 1080, 120))]
            self.assertEqual(login_prompt(image, **options), "at_mark")

    def test_calendar_gauge_must_remain_in_the_same_field_on_both_reads(self):
        from .vmos_panels import _known_calendar_field

        _, _, image, _ = self.gauge_receipt()
        with patch("portal.vmos_hud.read_stats", return_value={"stp": 4, "capacity": 50}):
            for second in ((136, 45, 163, 61), (145, 39, 164, 60), (145, 45, 447, 61), (145, 45, 164, 101)):
                self.assertFalse(_known_calendar_field(image, (145, 45, 164, 61), second, self.v.identity,
                                                       {"gauge_match": True}))
        with patch("portal.vmos_hud.read_stats", side_effect=[{"stp": 4, "capacity": 50}, {"capacity": 50}]):
            with self.assertRaises(Unrecognized):
                self.v._resume_login()
        self.v.phone.login_tap.assert_not_called()
        self.assertEqual(self.v.runner.current["login_probe"], "at_mark")
        self.assertFalse(self.v.runner.current["login_checks"]["gauge_stp"])

    def test_calendar_stat_decoding_does_not_use_a_lower_stone_counter_or_unread_bag_icon(self):
        from .vmos_panels import _known_calendar_field

        self.calendar_receipt()
        image = self.v.capture().image
        image[63:80, 447:534:2] = 255
        checks = {}
        def clear(box):
            checks.clear()
            return _known_calendar_field(image, box, box, self.v.identity, checks)
        with patch("portal.vmos_hud.read_stats", return_value={"stones": 5, "bag": 20}):
            self.assertFalse(clear((12, 82, 28, 96)))
            self.assertFalse(checks["at_stat_field"])
            with patch("portal.vmos_hud._read", return_value=""):
                self.assertFalse(clear((455, 65, 490, 78)))
                self.assertFalse(checks["at_stat_read"])
            with patch("portal.vmos_hud._read", return_value="5"):
                self.assertFalse(clear((455, 65, 490, 78)))
                self.assertTrue(checks["at_stat_read"])

    def test_calendar_receipt_stops_at_another_prompt_or_a_changed_second_frame(self):
        self.calendar_receipt()
        first, second = self.v.capture(), self.v.capture()
        second.image[679, 514, 0] ^= 1
        self.v.sequence = 0

        def capture():
            self.v.sequence += 1
            return first if self.v.sequence == 1 else second if self.v.sequence == 2 else SimpleNamespace(
                image=first.image, seq=self.v.sequence, captured=time.monotonic())

        self.v.capture = Mock(side_effect=capture)
        with self.assertRaises(Unrecognized):
            self.v.bind()
        self.assertEqual(self.v.runner.current["login_probe"], "calendar_mismatch")
        checks = self.v.runner.current["login_checks"]
        self.assertTrue(checks["tap_seen"])
        self.assertFalse(checks["tap_pair"])
        self.v.phone.login_tap.assert_not_called()
        self.v.sequence = 0
        second.image[679, 514, 0] ^= 1
        with patch("portal.vmos_visit.login_prompt", side_effect=["bonus", "bonus", "reward"]):
            self.v.phone.login_tap.return_value = {"seq": 3}
            with self.assertRaises(Unrecognized):
                self.v.bind()
            self.v.phone.login_tap.assert_called_once()
            self.assertNotIn("verified", self.lease)

    def test_calendar_requires_anchor_role_and_no_unexplained_mark_or_risk(self):
        rows, local, _ = self.calendar_receipt()
        image = self.v.capture().image
        checks = {}
        options = dict(receipt=self.v.rental.operator_calendar, identity=self.v.identity, checks=checks)
        self.assertEqual(login_prompt(image), "at_mark")
        self.assertEqual(login_prompt(image, **options), "bonus")
        self.assertTrue(checks["calendar_match"] and checks["at_name"] and checks["role_match"])
        self.assertTrue(checks.keys() <= LOGIN_CHECKS and all(type(v) is bool for v in checks.values()))
        with patch("portal.vmos_panels.same", return_value=False):
            self.assertEqual(login_prompt(image, **options), "calendar_mismatch")
        with patch.object(self.v.identity, "owns", return_value=False):
            self.assertEqual(login_prompt(image, **options), "identity")
        mark = rows[0]
        for change in (dict(y=400), dict(x=85, y=20), dict(words_complete=False), dict(text="a@b"),
                       dict(text="a@example.org"), dict(text="購@入"), dict(text="名@@名")):
            rows[:] = [dict(mark, **change)]
            self.assertNotEqual(login_prompt(image, **options), "bonus")
        rows[:] = [mark]
        local.append(dict(mark, text="支払い"))
        self.assertEqual(login_prompt(image, **options), "spend")

    def test_calendar_receipt_covers_only_static_hud_and_requires_complete_non_contact_row(self):
        rows, _, _ = self.calendar_receipt()
        image = self.v.capture().image
        checks = {}
        options = dict(receipt=self.v.rental.operator_calendar, identity=self.v.identity, checks=checks)
        image[:40, 108:144] = 97
        mark = rows[0]
        for x, y in ((50, 10), (144, 12), (110, 40), (420, 84)):
            rows[:] = [dict(mark, x=x, y=y)]
            self.assertEqual(login_prompt(image, **options), "bonus")
            self.assertTrue(checks["at_fixed"] and checks["at_complete"])
            self.assertFalse(checks["at_contact"] or checks["at_name"])
        for x, y in ((51, 10), (143, 39), (110, 39), (420, 85), (-1, 4), (483, 41)):
            rows[:] = [dict(mark, x=x, y=y)]
            self.assertEqual(login_prompt(image, **options), "at_mark")
            self.assertFalse(checks["at_fixed"])
        rows[:] = [dict(mark, x=330, text="a@b")]
        self.assertEqual(login_prompt(image, **options), "at_mark")
        self.assertTrue(checks["at_contact"])
        rows[:] = [mark]
        for x, y in ((107, 39), (144, 39), (130, 40), (539, 99)):
            changed = image.copy()
            changed[y, x, 0] ^= 1
            self.assertEqual(login_prompt(changed, **options), "calendar_mismatch")
        nonce = self.v.rental.operator_calendar[0]
        old = sha256(b"dorapo-calendar-v1\0" + nonce.encode() + b"\0" + image[114:680, 25:515].tobytes())
        options["receipt"] = (nonce, old.hexdigest())
        self.assertEqual(login_prompt(image, **options), "calendar_mismatch")

    def test_login_recovery_reports_only_the_latest_observed_checks_and_preserves_errors(self):
        self.configure_home_recheck()
        self.v.runner.resume_login = True
        state = self.v.runner.current
        for exc, expected in ((Unrecognized("failed"), "ocr_error"), (RuntimeError("broken"), None)):
            state.update(login_checks={"tap_exact": True}, login_probe="protected")
            self.screens("unknown")
            with patch("portal.vmos_panels.login_rows", side_effect=exc), self.assertRaises(type(exc)):
                self.v.bind()
            self.assertNotIn("login_checks", state)
            self.assertEqual(state.get("login_probe"), expected)
        self.v.phone.login_tap.assert_not_called()

    def test_home_recheck_stops_on_unknown_overlay_stale_frame_or_either_wrong_tag(self):
        self.configure_home_recheck()
        for issue in ("notice", "download", "unknown", "keyboard", "stale", "duplicate", "first_tag", "second_tag"):
            with self.subTest(issue=issue):
                self.screens("home", issue if issue in ("notice", "download", "unknown") else "home")
                first, second = self.v.capture(), self.v.capture()
                if issue.endswith("_tag"):
                    (first if issue == "first_tag" else second).image[43:63, 18:126] = 0
                if issue == "stale":
                    second.captured -= 60
                    first.captured -= 60
                if issue == "duplicate":
                    second.seq = first.seq
                self.v.phone.cmd.return_value = b"mInputShown=true" if issue == "keyboard" else b"mInputShown=false"
                frames = iter((first, second))

                def capture():
                    frame = next(frames)
                    self.v.sequence = frame.seq
                    return frame

                self.v.capture = Mock(side_effect=capture)
                with self.assertRaises(Unrecognized):
                    self.v.bind()
                self.assertNotIn("verified", self.lease)
                self.assertFalse(self.v.images)
        self.v.phone.act.assert_not_called()
        self.decide.assert_not_called()

    def test_home_recheck_requires_the_existing_role_and_consumed_permissions_before_capture(self):
        self.configure_home_recheck()
        self.screens("home", "home")
        for key in ("restored", "transfer_sent", "transfer_ack_sent", "transfer_confirmed", "download_sent"):
            with self.subTest(key=key), patch.dict(self.lease, {key: False}), self.assertRaises(Unrecognized):
                self.v.bind()
        for obj, key, value in ((self.v, "identity", None), (self.v.runner.tenant, "signature", b"other"),
                                (self.v.runner, "vmos_transfer", True), (self.v.runner, "vmos_download", True),
                                (self.v.runner, "recheck_transfer", None), (self.v.phone, "screen_log", Mock())):
            with self.subTest(key=key), patch.object(obj, key, value), self.assertRaises(Unrecognized):
                self.v.bind()
        self.v.capture.assert_not_called()
        self.v.rental.update.assert_not_called()
        self.v.phone.act.assert_not_called()

    def test_download_still_visible_after_input_can_be_observed_without_resubmitting(self):
        self.screens("download", "download", "download", "home")
        reader = self.known_download((359, 638), (359, 638))
        self.assertEqual(self.v.advance().seq, 5)
        self.assertEqual(self.inputs, [(2, dict(op="tap", x=718, y=1276))])
        self.assertTrue(self.lease["download_sent"])
        self.assertNotIn("MB", self.lease["event"])
        reader.assert_called_once()
        self.v.runner.screen_log.decision.assert_any_call(model="typesafe/jev-1.16", action="download",
                                                          outcome="executed", called=False)

    def test_unstable_button_must_match_a_second_frame(self):
        self.screens("download", "download", "home")
        self.known_download((359, 638), (360, 661))
        with patch("drapo.vision_agent.recover", return_value=FINISH) as agent:
            self.v.advance()
        agent.assert_called_once()
        self.assertFalse(self.inputs)
        self.assertNotIn("download_sent", self.lease)

    def test_known_download_template_cannot_override_model_wait(self):
        self.screens("download", "download", "home")
        reader = self.known_download()
        reader.return_value = Decision("wait", .99, 0, None)
        self.v.advance()
        self.assertEqual(reader.call_count, 2)
        self.assertFalse(self.inputs)

    def test_background_loading_text_cannot_hide_a_verified_download_dialog(self):
        self.screens("download", "download", "home")
        reader = self.known_download((359, 638), (359, 638))
        with patch("portal.menu_session.recognize", return_value=[dict(text="Now Loading")]):
            self.v.advance()
        reader.assert_called_once()
        self.assertEqual(self.inputs, [(2, dict(op="tap", x=718, y=1276))])

    def test_manual_import_waits_for_home_locally(self):
        self.lease["imported"] = True
        self.screens("unknown", "changed", "home")
        with patch("portal.vmos_update.mandatory_update", return_value=False):
            self.v.advance()
        self.decide.assert_not_called()
        self.assertFalse(self.inputs)

    def test_resumed_gift_notice_closes_once_then_reaches_home(self):
        self.screens("notice", "notice", "home")
        self.lease["download_sent"] = True
        self.v.runner.vmos_download = False
        self.decide.side_effect = decide
        self.v.phone.cmd.return_value = b"mInputShown=false"
        rows = [dict(text=t, confidence=.99) for t in
                ("竜石", "×", "1個 プレゼント!!", "ガチャ", "ショップ", "12345678")]
        close = Decision("tap", .99, .99, Box(.88, .296, .95, .326, .99))
        with (patch("portal.vmos_update.mandatory_update", return_value=False),
              patch("portal.menu_session.recognize", return_value=rows),
              patch("portal.vmos_fallback.read_menu", return_value=close) as jev):
            self.assertEqual(self.v.advance().seq, 4)
        jev.assert_called_once()
        self.assertEqual(set(jev.call_args.kwargs["options"]), {"tap", "home"})
        self.assertEqual(self.inputs, [(2, dict(op="tap", x=988, y=746))])

    def test_different_overlays_can_be_dismissed_in_order_but_a_stuck_one_is_not_replayed(self):
        self.screens("unknown", "unknown", "unknown", "changed", "changed", "home")
        self.decide.side_effect = decide
        self.v.phone.cmd.return_value = b"mInputShown=false"
        self.lease["download_sent"] = True
        self.v.runner.vmos_download = False
        close = Decision("tap", .99, .99, Box(.19, .60, .31, .62, .99))
        rows = [dict(text="閉じる", confidence=.99, x=98, y=718, w=74, h=28)]
        with (patch("portal.vmos_update.mandatory_update", return_value=False),
              patch("portal.menu_session.recognize", return_value=rows),
              patch("portal.vmos_fallback.read_menu", return_value=close) as jev):
            self.v.advance()
        self.assertEqual(jev.call_count, 2)
        self.assertEqual([seq for seq, _ in self.inputs], [2, 6])

    def test_first_binding_learns_after_role_check_and_replays_without_ocr(self):
        tenant = Tenant.objects.create(name="test", provider="vmos", handover={"vmos": {"installed_code": 42}})
        quest = Quest("a", "Festival", "Festival", 1, 12, "初級", timezone.now() + timedelta(hours=1))
        self.v.runner.memory = first = Memory(tenant, {}, quest)
        self.v.rental.t.character = "Test hero"
        self.v.check_first_name = Mock(side_effect=lambda *args: self.assertFalse(first.changes))
        self.v.enrol = Event()
        self.v.phone.cmd.return_value = b"mInputShown=false"
        self.decide.side_effect = decide
        self.enterContext(patch("portal.vmos_update.mandatory_update", return_value=False))
        self.enterContext(patch("portal.menu_session.recognize", return_value=[
            dict(text="閉じる", confidence=.99, x=98, y=718, w=74, h=28)]))
        close = Decision("tap", .99, .99, Box(.19, .60, .31, .62, .99))
        jev = self.enterContext(patch("portal.vmos_fallback.read_menu", return_value=close))
        self.screens("unknown", "unknown", "unknown", *["home"] * 5)
        self.v.bind()
        self.v.check_first_name.assert_called_once()
        self.assertEqual(jev.call_args.kwargs["hint"], "")
        tenant.signature = self.v.identity.raw
        tenant.save(update_fields=["signature"])
        first.flush()
        row = tenant.transitions.get()
        self.assertEqual((row.action, row.successor, row.expires_at), ("tap", "home", None))

        self.v.runner.memory = Memory(Tenant.objects.get(pk=tenant.pk), {})
        jev.return_value = Decision("unknown", 0, 0, None)
        jev.reset_mock()
        self.screens("unknown", "unknown", "home")
        with (patch("portal.menu_session.recognize", return_value=[]),
              patch("drapo.vision_agent.recover") as gemini):
            self.v.advance()
        jev.assert_not_called()
        gemini.assert_not_called()
        self.assertEqual(self.inputs[0][1], self.inputs[1][1])

        self.screens("unknown", "unknown", "unknown", "home")
        with (patch("portal.menu_session.recognize", return_value=[
                dict(text="閉じる", confidence=.99, x=98, y=718, w=74, h=28)]),
              patch("drapo.vision_agent.recover") as gemini):
            self.v.advance()
        gemini.assert_not_called()
        self.assertEqual(len(self.inputs), 3)
        self.v.runner.screen_log.decision.assert_any_call(
            model="local", action="tap", outcome="executed", called=False)

    def test_local_download_needs_authority_restore_and_pooled_transfer_confirmation(self):
        for flags in (dict(download_sent=True), dict(transfer_confirmed=False),
                      dict(restored=False), dict(imported=True), {}):
            with self.subTest(flags=flags), patch.dict(self.lease, flags):
                self.v.runner.vmos_download = bool(flags)
                with self.assertRaises(Unrecognized):
                    self.v.login_tap(Mock(), Proposal("download", target=(359, 638)))
        self.assertFalse(self.inputs)
        self.v.rental.update.assert_not_called()

    def test_unknown_change_and_wait_do_not_authorize_taps(self):
        self.screens("unknown", "changed", "changed", "home")
        self.decide.return_value = Proposal("wait")
        self.v.advance()
        self.assertEqual([c.args[1].seq for c in self.decide.call_args_list], [1, 2, 3])
        self.assertFalse(self.inputs)

    def test_fallback_download_uses_fresh_target_and_blocks_local_replay(self):
        self.screens("unknown", "unknown", "download", "download")
        self.decide.side_effect = lambda v, f, **kw: Proposal("download", v.capture(), (371, 665))
        with self.assertRaisesRegex(Unrecognized, "沒有重送"):
            self.v.advance()
        self.assertEqual(self.inputs, [(2, dict(op="tap", x=742, y=1330))])
        self.assertTrue(self.lease["download_sent"])
        log = self.v.runner.screen_log
        self.assertEqual([entry.kwargs["outcome"] for entry in log.decision.call_args_list],
                         ["executed", "rejected"])

    def test_agent_receives_next_frame_and_executes_second_tap_after_login_warning(self):
        self.screens("unknown", "unknown", "unknown", "changed", "changed", "home")
        self.names[70] = "home"
        self.v.runner.memory = Mock()
        self.decide.side_effect = decide
        self.lease["download_sent"] = True
        self.v.runner.vmos_download = False

        def rows(image):
            label = "パスワードを他人に教えないでください" if image[0, 0, 0] else "お知らせ"
            return [dict(text=label, confidence=.99, x=80, y=700, w=390, h=50)]

        steps = [RecoveryDecision("tap", None, None, None, points=point) for point in ((250, 610), (500, 610))]
        steps.append(FINISH)
        with (patch("portal.menu_session.recognize", side_effect=rows),
              patch("portal.vmos_fallback.read_menu", return_value=Decision("unknown", 0, 0, None)) as jev,
              patch("drapo.vision_agent.recover", side_effect=steps) as agent):
            self.assertEqual(self.v.advance().seq, 8)
        jev.assert_called_once()
        self.v.runner.memory.learn.assert_not_called()
        self.assertEqual([[f.seq for f in c.args[0]] for c in agent.call_args_list], [[2], [5], [8]])
        self.assertEqual(agent.call_args_list[1].kwargs["last_action"], dict(op="tap", x=250, y=610))
        self.assertEqual(self.inputs, [(3, dict(op="tap", x=270, y=1464)), (6, dict(op="tap", x=540, y=1464))])
        self.assertEqual([c.kwargs["outcome"] for c in self.v.runner.screen_log.decision.call_args_list],
                         ["proposed", "executed", "proposed", "executed", "proposed"])

    def test_integrated_927_mb_download_then_notice_each_count_once(self):
        self.screens("unknown", "unknown", "unknown", "changed", "changed", "home")
        self.decide.side_effect = decide
        self.v.phone.cmd.return_value = b"mInputShown=false"

        def labels(image):
            texts = ("データのダウンロード", "927MB", "キャンセル", "OK")
            if image[0, 0, 0]:
                self.assertTrue(self.lease["download_sent"])
                self.v.runner.vmos_download = False
                texts = ("お知らせ", "閉じる")
            return [dict(text=text, confidence=.98, x=98, y=718, w=74, h=28) for text in texts]

        responses = [RecoveryDecision("tap", None, None, None, points=(250, 610))] * 2 + [FINISH]
        with (patch("portal.menu_session.recognize", side_effect=labels),
              patch("portal.vmos_fallback.read_menu", return_value=Decision("unknown", 0, 0, None)),
              patch("drapo.vision_agent.recover", side_effect=responses) as model):
            self.v.advance()
        self.assertEqual(model.call_count, 3)
        self.assertEqual(model.call_args.kwargs["last_action"], dict(op="tap", x=250, y=610))
        self.assertEqual([[f.seq for f in call.args[0]] for call in model.call_args_list], [[2], [5], [8]])
        self.assertIn("Do not initiate another download", model.call_args.kwargs["goal"])
        self.assertEqual(self.inputs, [(seq, dict(op="tap", x=270, y=1464)) for seq in (3, 6)])
        records = [call.kwargs for call in self.v.runner.screen_log.decision.call_args_list]
        self.assertEqual([(row["action"], row["outcome"], row["called"]) for row in records],
                         [("tap", "proposed", True), ("download", "executed", False),
                          ("tap", "proposed", True), ("tap", "executed", False), ("finish", "proposed", True)])

    @patch.dict(os.environ, DRAPO_COMPONENT="worker", OPENROUTER_API_KEY="offline")
    def test_agent_teaches_verified_path_and_next_job_relocates_after_size_change(self):
        tenant = Tenant.objects.create(name="role", provider="vmos", handover={"vmos": {"installed_code": 42}})
        first = self.v.runner.memory = Memory(tenant, {})
        self.v.rental.t.character = "Test hero"
        self.v.check_first_name = Mock(side_effect=lambda *args: self.assertFalse(first.changes))
        self.v.enrol = Event()
        self.v.phone.cmd.return_value = b"mInputShown=false"
        self.decide.side_effect = decide
        self.enterContext(patch("portal.vmos_update.mandatory_update", return_value=False))
        self.screens("unknown", "unknown", "unknown", "changed", "changed", *["home"] * 5)
        jev = self.enterContext(patch("portal.vmos_fallback.read_menu", return_value=Decision("unknown", 0, 0, None)))
        calls = []

        def post(url, *, json, **kwargs):
            calls.append(json)
            fn = (dict(name="tap", arguments='{"x":250,"y":610}') if len(calls) <= 2
                  else dict(name="finish", arguments="{}"))
            msg = dict(role="assistant", tool_calls=[dict(type="function", function=fn)])
            response = Response()
            response.status_code = 200
            response.json = lambda **kw: dict(model=json["model"], choices=[dict(message=msg, finish_reason="tool_calls")])
            return response

        def rows(image):
            download = not self.lease.get("download_sent")
            x, y = (98, 718) if not moved else (323, 623)
            return [dict(text="ゲームデータのダウンロード" if download else "お知らせ", confidence=.98,
                         x=105, y=285, w=330, h=35),
                    dict(text="860MB" if moved else "928MB", confidence=.98, x=210, y=410, w=110, h=29),
                    dict(text="キャンセル", confidence=.98, x=15, y=y, w=80, h=28),
                    dict(text="OK" if download else "閉じる", confidence=.97, x=x, y=y, w=74, h=28)]

        moved = False
        self.enterContext(patch("portal.menu_session.recognize", side_effect=rows))
        self.enterContext(patch("requests.Session.post", side_effect=post))
        self.v.bind()
        self.v.check_first_name.assert_called_once()
        self.assertEqual([tap["x"] for _, tap in self.inputs], [270, 270])
        self.assertEqual(len(calls), 3)
        self.assertEqual(json.loads(calls[1]["messages"][1]["content"][0]["text"])["last_action"],
                         dict(op="tap", x=250, y=610))
        self.assertNotIn("download", {t["function"]["name"] for t in calls[1]["tools"]})
        tenant.signature = self.v.identity.raw
        tenant.save(update_fields=["signature"])
        first.flush()
        self.assertTrue(tenant.transitions.get(action="download").successor.startswith("#"))
        self.assertEqual(tenant.transitions.get(action="tap").successor, "home")
        for row in tenant.transitions.all():
            self.assertRegex(row.cue, r"^@[0-9a-f]{23}$")

        moved = True
        self.lease.pop("download_sent")
        self.v.runner.vmos_download = True
        fresh = self.v.runner.memory = Memory(tenant, {})
        self.screens("unknown", "unknown", "changed", "changed", "home")
        self.v.advance()
        self.assertEqual([tap for _, tap in self.inputs[2:]], [dict(op="tap", x=720, y=1274)] * 2)
        self.assertEqual(fresh.counts["memory"], 2)
        self.assertEqual(fresh.counts["replayed"], 2)
        jev.assert_called_once()
        self.assertEqual(len(calls), 3)
        self.assertFalse(fresh.changes)
        self.v.menu_session.observed("home")
        self.assertEqual(fresh.counts["replay_success"], 2)

    def test_fallback_cannot_bypass_download_policy_or_infer_home(self):
        for kind in ("home", "transfer", "stop", "download"):
            with self.subTest(kind=kind):
                self.screens("unknown", "unknown", "unknown")
                self.decide.side_effect = lambda v, f, **kw: Proposal(kind, v.capture(), (365, 648))
                self.lease["download_sent"] = True
                with self.assertRaises(Unrecognized):
                    self.v.advance()
        self.assertFalse(self.inputs)
        self.v.rental.update.assert_not_called()
        self.v.runner.screen_log.decision.assert_called_with(model="google/gemini-4-neon", action="download",
                                                            outcome="rejected", called=False)

    def test_daily_login_accepts_home_without_a_name_match(self):
        self.screens("unknown", "unknown", "home")
        self.v.runner.vmos_download = False
        self.lease["download_sent"] = True
        self.v.identity = Mock()
        self.v.identity.owns.return_value = False
        with patch("portal.vmos_visit.read_menu", return_value=Decision("home", 1, 0, None)):
            self.v.login()
        self.v.identity.owns.assert_not_called()
        self.assertTrue(self.v.images)

    def test_cancelled_stale_and_rejected_model_responses_cannot_tap(self):
        def cancelled(v, frame, **kwargs):
            fresh = v.capture()
            v.guard.set()
            return Proposal("tap", fresh, (411, 420))

        for reply in (cancelled, lambda v, f, **kw: Proposal("tap", f, (411, 420)), Unrecognized("stop")):
            self.v.guard.clear()
            self.screens("unknown", "unknown", "unknown")
            self.decide.side_effect = reply
            with self.assertRaises(Unrecognized):
                self.v.advance()
        self.assertFalse(self.inputs)

    def test_post_transfer_agent_controls_v08_through_detour_and_free_reward(self):
        phone = self.v.phone = V08("offline", "test")
        phone.size = (720, 1600)
        phone.pin = Mock()
        phone.foreground = Mock(return_value=PACKAGE)
        phone.cmd = Mock(return_value=b"mInputShown=false")
        self.decide.side_effect = decide
        self.lease["download_sent"] = True
        self.v.runner.vmos_download = False
        self.v.runner.memory = memory = Mock()
        memory.recommend.return_value = None
        self.names = {0: "unknown", 70: "changed", 120: "home"}

        def image(level):
            frame = np.full((1600, 720, 3), level, np.uint8)
            frame[250:750:3, 50:400] = 210
            return frame

        phone.image = Mock(side_effect=map(image, [0, 0, 0, 0, 70, 70, 95, 95, 0, 0, 120]))
        steps = [RecoveryDecision(name, None, None, None, points=points) for name, points in (
            ("screenshot", ()), ("tap", (900, 300)), ("swipe", (750, 500, 250, 500)),
            ("back", ()), ("tap", (500, 625)), ("finish", ()))]
        rewards = [dict(text="受け取る", confidence=.99, x=212, y=728, w=114, h=48)]
        with (patch("portal.vmos_update.mandatory_update", return_value=False),
              patch("portal.menu_session.recognize", return_value=rewards),
              patch("portal.vmos_fallback.read_menu", return_value=Decision("unknown", 0, 0, None)) as jev,
              patch("drapo.vision_agent.recover", side_effect=steps) as agent):
            self.assertEqual(self.v.advance().seq, 15)
        jev.assert_called_once()
        self.assertEqual([[f.seq for f in c.args[0]] for c in agent.call_args_list],
                         [[2], [3], [6], [9], [12], [15]])
        self.assertEqual(agent.call_args_list[-2].kwargs["last_action"], dict(op="back"))
        self.assertIn("free login rewards", agent.call_args.kwargs["goal"])
        self.assertEqual([c.args[2:] for c in phone.cmd.call_args_list if c.args[1] == "input"], [
            ("tap", 648, 480), ("swipe", 540, 800, 180, 800, 375),
            ("keyevent", "KEYCODE_BACK"), ("tap", 360, 1000)])
        memory.learn.assert_not_called()
        self.v.menu_session.observed("home")
        memory.learn.assert_called_once()
        self.assertEqual(len(memory.learn.call_args.args[1]), 1024)
        self.assertEqual(memory.learn.call_args.args[2:], ("tap", "home"))
        self.assertTrue(memory.learn.call_args.kwargs["landmark"].startswith("@"))

    def test_v08_login_checks_foreground_once_between_capture_and_tap(self):
        phone = self.v.phone = V08("offline", "test")
        phone.size = (720, 1600)
        png = cv.imencode(".png", np.zeros((1600, 720, 3), np.uint8))[1].tobytes()
        now = 0
        latency = 1

        def command(*args):
            nonlocal now
            if args[0] == "exec-out":
                now += 2.5
                return png
            if args[1] == "input":
                self.inputs.append(args)
                return b""
            now += latency
            if args[1] == "settings":
                return b"test"
            self.assertEqual(args[1], "dumpsys")
            return f"mCurrentFocus=Window{{u0 {PACKAGE}/.Main}}".encode()

        phone.cmd = command
        title = Page("title", (250, 622))
        with patch("time.monotonic", side_effect=lambda: now):
            frame = self.v.capture()
            self.v.login_tap(frame, title)
            self.assertEqual(now - frame.captured, 6.5)
            self.assertEqual(self.v.sequence, 2)

            latency = 1.5
            frame = self.v.capture()
            with self.assertRaises(StaleTap):
                self.v.login_tap(frame, title)
            self.assertEqual(now - frame.captured, 8.5)
            self.v.runner.screen_log.failure.assert_called_once_with("login", "stale", elapsed_ms=8500)
            self.assertEqual(phone.sequence, frame.seq)
        self.assertEqual(self.inputs, [("shell", "input", "tap", 333, 829)])

    def test_frame_precheck_does_not_authorize_a_later_tap(self):
        self.screens("notice")
        frame = self.v.capture()
        frame.captured = 128.0
        with patch("portal.vmos_visit.time.monotonic", return_value=frame.captured + 8) as clock:
            self.v.check_frame(frame)
            clock.return_value += .01
            with self.assertRaises(StaleTap):
                self.v.check_frame(frame)
            with self.assertRaises(StaleTap):
                self.v.tap(frame, (250, 622))
        self.v.phone.act.assert_not_called()

    def test_invalid_tap_is_distinct_from_expiry(self):
        self.screens("notice")
        frame = self.v.capture()
        for seq, age, point in ((0, 9, (250, 622)), (1, -10, (250, 622)), (1, 9, (-1, 622))):
            frame.seq, frame.captured = seq, time.monotonic() - age
            with self.assertRaises(Unrecognized) as error:
                self.v.tap(frame, point)
            self.assertNotIsInstance(error.exception, StaleTap)
        self.v.phone.act.assert_not_called()

    def test_last_foreground_roundtrip_and_acknowledgement_are_guarded(self):
        self.screens("notice", "notice")
        frame = self.v.capture()

        def delayed(action, *, frame, before_input):
            frame.captured -= 9
            before_input()
            self.fail("stale tap")

        self.v.phone.act.side_effect = delayed
        with self.assertRaises(Unrecognized):
            self.v.tap(frame, (300, 600))
        self.v.phone.act.side_effect = None
        self.v.phone.act.return_value = {"seq": 7}
        with self.assertRaisesRegex(Unrecognized, "沒有重送"):
            self.v.login_tap(self.v.capture(), Page("notice", (300, 600), source="model"))
        self.v.runner.screen_log.decision.assert_called_once_with(model="google/gemini-4-neon", action="notice",
                                                                 outcome="failed", called=False)

    def test_title_fallback_opens_only_a_blank_form(self):
        self.lease.clear()
        self.lease["restored"] = True
        self.decide.side_effect = lambda v, f, **kw: Proposal("transfer", v.capture(), (401, 1095))
        self.v.rental.check = Mock()
        self.screens("unknown", "unknown", "unknown", "unknown", "unknown")
        with (patch("portal.vmos_transfer.read_page", side_effect=[UNKNOWN, UNKNOWN, Page("form"), Page("form")]),
              self.assertRaisesRegex(Unrecognized, "空白")):
            Transfer(self.v).run()
        self.assertTrue(self.decide.call_args.kwargs["before_transfer"])
        self.assertEqual(self.inputs, [(3, dict(op="tap", x=802, y=2190))])
        log = self.v.runner.screen_log
        log.decision.assert_called_once_with(model="google/gemini-4-neon", action="transfer",
                                             outcome="executed", called=False)
        log.known.assert_called()

    def test_no_model_for_fields_or_transfer_outcomes(self):
        for expected, known, form_only in (({"form"}, Page("form"), True),
                                           ({"complete"}, Page("complete"), False)):
            self.screens("unknown", "unknown", "unknown", "unknown")
            with patch("portal.vmos_transfer.read_page", side_effect=[UNKNOWN, UNKNOWN, known, known]):
                Transfer(self.v).stable(expected, 20, form_only=form_only)
        self.screens("unknown")
        with patch("portal.vmos_visit.rectangles", return_value=[(95, 512, 346, 30)]), self.assertRaises(Unrecognized):
            self.v.login_state(self.v.capture(), None, time.monotonic() + 20, before_transfer=True)
        self.decide.assert_not_called()

    def timed_login_prompts(self, readings, *, write_delay=0, reference_frames=()):
        self.configure_home_recheck()
        self.screens(*("home" if kind == "home" else "unknown" for _, _, kind in readings))
        capture = self.v.capture
        start = float(int(time.monotonic()))
        now = [start]
        self.enterContext(patch("portal.vmos_visit.time", monotonic=lambda: now[0]))

        def frame():
            f = capture()
            now[0] = f.captured = start + readings[capture.call_count-1][0]
            return f

        def prompt(image, **kw):
            _, duration, kind = readings[capture.call_count-1]
            if capture.call_count in reference_frames:
                kw["checks"]["claim_reference"] = True
            now[0] += duration
            return kind

        def submit(kind, *, frame, before_input):
            before_input()
            self.lease.setdefault("login_prompts", []).append(kind)
            now[0] += write_delay
            before_input()
            self.inputs.append((kind, frame.seq))
            return {"seq": frame.seq+1}

        self.v.capture = Mock(side_effect=frame)
        self.enterContext(patch("portal.vmos_visit.login_prompt", side_effect=prompt))
        self.v.phone.login_tap.side_effect = submit

    def test_login_reward_and_ticket_accept_individually_fresh_pairs_without_a_pause(self):
        self.timed_login_prompts([(0, 5, "reward"), (5, 5, "reward"), (12, 8, "ticket"), (20, 8, "ticket"),
                                  (30, 0, "home")])
        self.v._resume_login()
        self.assertEqual(self.inputs, [("reward", 2), ("ticket", 5)])
        self.assertEqual(self.lease["login_prompts"], ["reward", "ticket"])
        self.assertEqual([c.args for c in self.v.pause.call_args_list], [(1.3,), (1.3,)])

    def test_login_reward_discards_stale_frames_and_excessive_gaps_without_existing_checks(self):
        self.timed_login_prompts([(0, 9, "reward"), (10, 4, "reward"), (19, 5, "reward"), (24, 5, "reward"),
                                  (31, 0, "home")])
        self.v._resume_login()
        self.assertEqual(self.inputs, [("reward", 4)])
        checks = self.v.runner.current["login_checks"]
        self.assertTrue(checks["tap_frame_expired"] and checks["tap_gap_expired"])

    def test_info_close_is_never_repeated_after_ack(self):
        self.timed_login_prompts([(0, 5, "login_info"), (5, 5, "login_info"), (12, 0, "login_info")])
        with self.assertRaises(Unrecognized):
            self.v._resume_login()
        self.assertEqual(self.inputs, [("login_info", 2)])
        self.assertEqual(self.lease["login_prompts"], ["login_info"])
        self.assertEqual(self.v.runner.current["login_probe"], "repeat")

    def test_ticket_layout_blocks_home_when_all_other_cues_are_absent(self):
        from .vmos_visit import _blocked

        image = np.zeros((1200, 540, 3), np.uint8)
        with (patch("portal.vmos_visit.seen", return_value=False) as seen,
              patch("portal.vmos_visit.ticket_layout", return_value=True) as layout):
            self.assertTrue(_blocked(image))
            layout.assert_called_once_with(image)
            layout.return_value = False
            self.assertFalse(_blocked(image))
            seen.return_value = True
            self.assertTrue(_blocked(image))
            self.assertEqual(layout.call_count, 2)

    def test_login_ticket_never_pairs_a_reference_with_an_ordinary_frame_in_either_order(self):
        self.timed_login_prompts([(0, 5, "ticket"), (5, 5, "ticket"), (10, 5, "ticket"), (15, 5, "ticket"),
                                  (22, 0, "home")], reference_frames=(1, 3, 4))
        self.v._resume_login()
        self.v.phone.login_tap.assert_called_once()
        self.assertEqual(self.inputs, [("ticket", 4)])
        self.assertEqual(self.lease["login_prompts"], ["ticket"])

    def test_login_ticket_never_retries_after_the_lease_write_expires_the_last_frame(self):
        self.timed_login_prompts([(0, 5, "ticket"), (5, 5, "ticket")], write_delay=4)
        with self.assertRaises(StaleTap):
            self.v._resume_login()
        self.v.phone.login_tap.assert_called_once()
        self.assertEqual(self.lease["login_prompts"], ["ticket"])
        self.assertEqual(self.inputs, [])

    def test_login_notice_and_unattested_bonus_still_require_fresh_first_frame(self):
        for kind in ("notice", "bonus"):
            with self.subTest(kind=kind):
                self.timed_login_prompts([(0, 5, kind), (6, 5, kind)])
                with self.assertRaises(Unrecognized):
                    self.v._resume_login()
                self.v.phone.login_tap.assert_not_called()
                self.v.pause.assert_called_with(.35)

    def test_login_reward_never_pairs_a_reference_with_an_ordinary_frame_in_either_order(self):
        self.timed_login_prompts([(0, 5, "reward"), (5, 5, "reward"), (10, 5, "reward"), (15, 5, "reward"),
                                  (22, 0, "home")], reference_frames=(1, 3, 4))
        self.v._resume_login()
        self.v.phone.login_tap.assert_called_once()
        self.assertEqual(self.inputs, [("reward", 4)])
        self.assertEqual(self.lease["login_prompts"], ["reward"])
