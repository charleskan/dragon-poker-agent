import asyncio
from base64 import b64encode
from datetime import datetime, timezone
import secrets
import subprocess
import time

from django.db import connections, transaction

from drapo.jev import Decision
from drapo.jev_screen import _still
from drapo.registration import Unrecognized, clean
from drapo.stream import SessionGuard
from drapo.vision_agent import GESTURES
from .cloud_visit import CloudVisit
from .game import read_rows, stamp
from .jev_menu import point, read_menu
from .menu_session import MenuSession, WAIT, device_action
from .menus import UnsafeMenu
from .models import Job, Tenant
from .transfer_screen import Page, UNKNOWN, rectangles
from .vmos_panels import (
    BUTTONS, LOGIN_PROMPTS, info_layout, login_identity_changed, login_prompt, name_strip, seen, ticket_layout,
)
from .vmos_route import MENU_MAX_AGE, NavigationIncomplete, V08Identity, readings
from .vmos_transfer import Transfer, transfer_title
from .vmos_update import check_prompt, UpdateRequired


_LOBBY = ("The game home lobby is visible, even if Special is grey or still loading.", None)
_HOME_BUTTON = "the ホーム button in the bottom navigation bar"
_RETURN = {
    "home": _LOBBY,
    "event_list": ("The list of Special dungeon event banners.", _HOME_BUTTON),
    "collab": ("A Special event detail page with a dungeon entrance.", _HOME_BUTTON),
    "difficulty": ("A Special event dungeon difficulty list.", _HOME_BUTTON),
    "dungeon": ("An ordinary dungeon selection, area or stage list.", _HOME_BUTTON),
    "cards": ("The Cards menu, main deck list or SP equipment page.", _HOME_BUTTON),
}


def _blocked(image):
    return any(seen(image, cue) for cue in (*BUTTONS, "depart", "depart_414")) or ticket_layout(image) or info_layout(image)


class StaleTap(Unrecognized):

    def __init__(self, age, limit):
        self.elapsed_ms = round(age * 1000)
        super().__init__(f"VMOS 畫面已超過 {limit} 秒，未送出點擊。")


class VmosVisit(CloudVisit):
    menu_max_age = MENU_MAX_AGE

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.menu_session = MenuSession(clock=lambda: time.monotonic())

    async def __call__(self, phone, args, stop):
        budget = min(2200 if self.enrol is not None or self.events_only else 820, args.vmos_until - time.monotonic())
        self.guard = SessionGuard(stop, budget)
        self.cancel, self.phone, self.args = stop, phone, args
        self.sequence = None
        return await asyncio.to_thread(self._run)

    def _run(self):
        try:
            return self.session()
        finally:
            connections.close_all()

    def check_frame(self, frame, max_age=8, until=None):
        self.check()
        if frame.seq != self.sequence:
            raise Unrecognized("VMOS 畫面序號已改變，未送出點擊。")
        now = time.monotonic()
        age = now - frame.captured
        if age > max_age:
            raise StaleTap(age, max_age)
        if not age >= 0:
            raise Unrecognized("VMOS 畫面時間無效，未送出點擊。")
        if self.menu_session.until is not None and now >= self.menu_session.until:
            raise NavigationIncomplete("選單核對已逾時，沒有操作。")
        if until is not None and until <= datetime.now(timezone.utc):
            raise Unrecognized("活動已結束，沒有點擊。")

    def _act(self, frame, action, max_age, until=None):
        def fresh():
            self.check_frame(frame, max_age, until)

        fresh()
        reply = self.phone.act(action, frame=frame, before_input=fresh)
        seq = reply.get("seq") if isinstance(reply, dict) else None
        if type(seq) is not int or seq != frame.seq + 1:
            raise UnsafeMenu("未收到 VMOS 操作確認，沒有重送。")
        self.sequence = seq

    def tap(self, frame, point, *, max_age=8, until=None):
        if not point or not (0 <= point[0] < 540 and 0 <= point[1] < 1200):
            raise Unrecognized("VMOS 按鈕位置無效，未送出點擊。")
        self._act(frame, dict(op="tap", x=2*point[0], y=2*point[1]), max_age, until)
        self.pause(1.3)

    def manual(self, reason):
        self.menu_session.reset()
        if "grant" in self.rental.lease:
            raise Unrecognized("遊戲畫面需要管理員核對，已停止引繼。")
        self.rental.update()
        self.runner.current.pop("transferStep", None)
        self.runner.current["checkDownload"] = self.runner.vmos_download
        self.runner.current["alreadySent"] = bool(self.rental.lease.get("transfer_sent"))
        self.update(reason + " 等候期間暫停讀取畫面，請在 VMOSCloud 核對原機。", phase="handoff")
        end = min(time.monotonic() + 600, self.args.vmos_until)
        while not self.enrol.wait(.25):
            self.check()
            if time.monotonic() >= end:
                raise Unrecognized("已到等候上限，請稍後接續同一部 VMOS 手機。")
        self.rental.update()
        self.update("已收到持有人確認，正在核對遊戲畫面。", phase="login")
        self.sequence = None

    def login_state(self, frame, unknown, deadline, *, before_transfer=False):
        im = frame.image
        if before_transfer:
            if rectangles(im):
                raise Unrecognized("仍有遊戲輸入欄，請直接在原機處理。")
            if unknown is None or not _still(unknown.image, im, None):
                return frame, UNKNOWN
            check_prompt(self.phone, self.rental, im)
        else:
            lease = self.rental.lease
            if not (lease.get("transfer_confirmed") and lease.get("restored") and not lease.get("imported")):
                if seen(im, "title") or transfer_title(im):
                    return frame, Page("title", BUTTONS["title"])
                check_prompt(self.phone, self.rental, im)
                return frame, Page("wait")
        from .vmos_fallback import decide
        self.check()
        if time.monotonic() >= deadline:
            raise Unrecognized("已達登入畫面核對時限。")
        proposal = decide(self, frame, before_transfer=before_transfer, deadline=deadline)
        self.check()
        if time.monotonic() >= deadline:
            raise Unrecognized("已達登入畫面核對時限。")
        if proposal.kind == "wait":
            return frame, Page("wait")
        if not before_transfer and proposal.kind == "home" and proposal.frame is frame:
            return frame, Page("home")
        operations = {"transfer"} if before_transfer else GESTURES.keys() | {"download"}
        if (proposal.kind not in operations or proposal.frame is None
                or proposal.frame.seq != frame.seq + 1 or proposal.frame.seq != self.sequence):
            raise Unrecognized("未能核對登入畫面，沒有操作。")
        return proposal.frame, proposal

    def _outcome(self, kind, outcome, source):
        if log := getattr(self.runner, "screen_log", None):
            from drapo import jev, vision_agent
            model = {"jev": jev.MODEL, "model": vision_agent.MODEL, "local": "local"}[source]
            log.decision(model=model, action=kind, outcome=outcome, called=False)

    def _authorize_prompt(self, kind, sent):
        if kind in sent:
            raise Unrecognized("相同提示仍在畫面上，沒有重送。")
        lease = self.rental.lease
        downloaded = lease.get("download_sent") is True
        if kind != "download":
            self.rental.update()
            return
        if downloaded or not self.runner.vmos_download:
            raise Unrecognized("下載提示仍在畫面上，沒有重送。請聯絡管理員。")
        if not lease.get("restored") or lease.get("imported") or (
                self.rental.t.pool and not lease.get("transfer_confirmed")):
            raise Unrecognized("未能核對引繼完成紀錄，沒有下載。")
        self.rental.update(download_sent=True, event="確認一次已核對的遊戲資源下載")
        self.update("已核對下載提示，正在等候遊戲資料。", phase="download")

    def login_tap(self, frame, page, *, sent=(), transfer_check=None):
        outcome = "rejected"
        try:
            self.check()
            if transfer_check:
                transfer_check()
            else:
                self._authorize_prompt(page.kind, sent)
            outcome = "failed"
            if gesture := getattr(page, "gesture", None):
                self._act(frame, device_action(gesture), MENU_MAX_AGE)
                self.pause(1.3)
            else:
                self.tap(frame, page.target)
            outcome = "executed"
        except StaleTap as exc:
            if log := getattr(self.runner, "screen_log", None):
                phase = "transfer" if transfer_check else "download" if page.kind == "download" else "login"
                log.failure(phase, "stale", elapsed_ms=exc.elapsed_ms)
            raise
        finally:
            if page.source in ("model", "jev", "local"):
                self._outcome("transfer" if transfer_check else page.kind, outcome, page.source)

    def advance(self, first=None):
        sent = set()
        deadline = self.navigation_deadline
        session = self.menu_session
        session.reset()
        previous = None
        while time.monotonic() < deadline:
            frame, first = first if first is not None else self.capture(), None
            if session.review_source != "model":
                if seen(frame.image, "home") and not _blocked(frame.image):
                    return frame
            frame, page = self.login_state(frame, None, deadline)
            if page.kind == "wait":
                if time.monotonic() >= deadline:
                    raise Unrecognized("未能核對下一個畫面，請直接在 VMOSCloud 查看原機。")
                previous = None
                self.pause(3)
                continue
            kind = page.kind
            if not page.source and (log := getattr(self.runner, "screen_log", None)):
                log.known()
            if kind == "home":
                return frame
            if not page.source and not (previous and page.matches(previous)):
                previous = page
                self.pause(.6)
                continue
            self.login_tap(frame, page, sent=sent)
            if not page.source or kind == "download":
                sent.add(kind)
            if page.source and session.frames:
                session.expect(kind, page.gesture)
            else:
                session.reset()
            previous = None
        raise Unrecognized("VMOS 遊戲載入已達等候上限。")

    def confirm_tag(self, tag):
        self.rental.update()
        runner = self.runner
        until = min(time.monotonic() + 180, self.args.vmos_until)
        token = secrets.token_hex(16)
        rows = Job.objects.filter(pk=runner.job_id, execution=runner.execution)
        with transaction.atomic():
            job = rows.select_for_update().get(active=True, stop="")
            job.options["roleCheck"] = dict(token=token, tag=b64encode(tag.raw).decode("ascii"),
                                            revision=runner.tenant.revision, device=runner.tenant.device,
                                            expires=time.time()+until-time.monotonic())
            job.save(update_fields=["options"])
        try:
            self.update("角色名稱未能自動辨認。請核對遊戲顯示的名稱。", phase="role")
            while time.monotonic() < until:
                self.pause(1)
                options = rows.filter(active=True, stop="").values_list("options", flat=True).first()
                check = (options or {}).get("roleCheck", {})
                if check.get("token") != token:
                    break
                if check.get("approved") is True:
                    self.rental.update()
                    return
            raise Unrecognized("未能確認角色名稱，沒有綁定。")
        finally:
            with transaction.atomic():
                job = rows.select_for_update().first()
                if job and job.options.pop("roleCheck", None):
                    job.save(update_fields=["options"])

    def home_pair(self, first=None, *, retry=True, native_only=False):
        if first is None:
            first = self.capture()
        if native_only:
            self.check_frame(first)
        login = native_only and getattr(self.runner, "resume_login", False) is True
        if login:
            self.runner.current.pop("login_checks", None)
            self.runner.current.pop("login_probe", None)
        self.pause(.35)
        second = self.capture()
        if native_only:
            from .vmos_unknown import keyboard_hidden
            if second.seq != first.seq + 1 or second.captured < first.captured:
                if login:
                    self.runner.current["login_probe"] = "stale"
                raise Unrecognized("未能核對原機連續首頁畫面，沒有操作。")
            if not keyboard_hidden(self.phone):
                if login:
                    self.runner.current["login_probe"] = "keyboard"
                raise Unrecognized("未能核對原機連續首頁畫面，沒有操作。")
            if login:
                kind = self._login_prompt(second.image, seen(second.image, "home"))
                if kind != "home":
                    raise Unrecognized("原機仍有登入提示，未完成核對。")
            self.check_frame(second)
        for f in (first, second):
            if _blocked(f.image) or native_only and (rectangles(f.image) or transfer_title(f.image)):
                raise Unrecognized("遊戲首頁仍有其他前景，未完成綁定。")
            if not seen(f.image, "home"):
                if native_only:
                    raise Unrecognized("未能在原機辨認角色首頁，沒有操作。")
                result = read_menu(f.image, goal="Verify the unobstructed home lobby.",
                                   options={"home": _LOBBY}, screen_log=getattr(self.runner, "screen_log", None))
                if result.choice != "home":
                    raise Unrecognized("未能確認遊戲首頁，未完成綁定。")
        tag = self.identity or V08Identity.capture(first.image)
        if not all(tag.owns(f.image) for f in (first, second)):
            if retry and not native_only and self.identity is not None:
                self.pause(.6)
                return self.home_pair(retry=False)
            raise UnsafeMenu("角色畫面與原有登記不符，沒有繼續。")
        return tag, first, second

    def check_first_name(self, tag, first, second):
        expected = clean(self.character)
        try:
            if expected and all(clean(read_rows([name_strip(f.image)])[0]) == expected for f in (first, second)):
                return
        except Unrecognized:
            self.check()
        self.confirm_tag(tag)

    def _prepare_login(self):
        lease = self.rental.lease
        delegated = "grant" in lease or bool(self.rental.t.pool)
        resume = bool(lease.get("imported") or lease.get("transfer_sent"))
        automatic = self.runner.vmos_transfer
        if automatic and not resume:
            try:
                Transfer(self).run()
            except UpdateRequired:
                raise
            except Unrecognized:
                self.check()
                if delegated or self.runner.current.get("transferStep") or self.rental.lease.get("transfer_sent"):
                    raise
                automatic = False
        if not automatic and not resume:
            if delegated:
                raise Unrecognized("引繼授權不符，請聯絡管理員。")
            self.manual("請在 VMOS 原機完成遊戲登入，核對指定角色後確認。")
        if resume or automatic or self.runner.vmos_download:
            try:
                if lease.get("imported"):
                    self.login()
                else:
                    self.advance()
            except UpdateRequired:
                raise
            except Unrecognized:
                self.check()
                if delegated or resume:
                    raise
                self.runner.vmos_download = False
                self.manual("已停止自動操作。請直接進入已引繼角色的首頁。")

    def _login_prompt(self, image, home, receipt=None):
        state = self.runner.current
        checks = {}
        try:
            recorded = self.rental.lease.get("login_prompts", [])
            kind = login_prompt(image, home=home, checks=checks, receipt=receipt, identity=self.identity,
                                after_bonus="bonus" in recorded, after_reward="reward" in recorded)
        except (Unrecognized, OSError, subprocess.SubprocessError, UnicodeError):
            state["login_probe"] = "ocr_error"
            raise
        finally:
            history = getattr(self, "_calendar_stats", {})
            if receipt is not None and "tap_crop" in checks:
                history["tap_seen"] = history.get("tap_seen", False) or checks["tap_crop"]
                history.setdefault("tap_pair", False)
            checks.update(history)
            if checks:
                state["login_checks"] = checks
        state["login_probe"] = kind
        return kind

    def _resume_login(self):
        from .vmos_runtime import _LoginReader
        from .vmos_unknown import keyboard_hidden
        state = self.runner.current
        last = previous = None
        calendar = getattr(self.rental, "operator_calendar", None)
        self._calendar_stats = {}
        submitted = False
        until = min(self.navigation_deadline, time.monotonic()+120)
        while time.monotonic() < until:
            state.pop("login_probe", None)
            state.pop("login_checks", None)
            if type(self.phone) is _LoginReader and self.phone.checks_on_observe:
                frame = self.frame(self.sequence)
                self.sequence = frame.seq
            else:
                frame = self.capture()
            self.check_frame(frame)
            if not keyboard_hidden(self.phone):
                state["login_probe"] = "keyboard"
                break
            if transfer_title(frame.image):
                state["login_probe"] = "transfer_title"
                break
            if login_identity_changed(frame.image, self.identity):
                state["login_probe"] = "identity"
                break
            home = seen(frame.image, "home") and not _blocked(frame.image)
            kind = self._login_prompt(frame.image, home, None if submitted else calendar)
            if home and kind == "home":
                return frame
            if calendar is not None and (submitted or kind not in ("bonus", "tap_wait")):
                break
            if kind not in (*LOGIN_PROMPTS, "tap_wait"):
                break
            cue = "bonus" if kind == "tap_wait" else kind
            if cue in self.rental.lease.get("login_prompts", []):
                state["login_probe"] = "repeat"
                break
            state["login_probe"] = "stale"
            gauge = calendar is not None and state.get("login_checks", {}).get("gauge_match") is True
            pair_fresh = gauge or (calendar is None and kind in ("reward", "ticket", "reward_ack", "login_info"))
            try:
                self.check_frame(frame)
            except StaleTap:
                if not pair_fresh:
                    raise
                self._calendar_stats["tap_frame_expired"] = True
                state.setdefault("login_checks", {}).update(self._calendar_stats)
                last = previous = None
                continue
            if previous is not None and (frame.seq != previous.seq+1 or frame.captured < previous.captured):
                break
            if pair_fresh and previous is not None and frame.captured-previous.captured > 8:
                self._calendar_stats["tap_gap_expired"] = True
                state.setdefault("login_checks", {}).update(self._calendar_stats)
                last = previous = None
            pair = (cue, kind in ("reward", "ticket") and state.get("login_checks", {}).get("claim_reference") is True)
            if last == pair and kind != "tap_wait":
                def fresh():
                    self.check_frame(frame)
                    now = time.monotonic()
                    if now >= until or not pair_fresh and now-previous.captured > 8:
                        state["login_probe"] = "stale"
                        raise Unrecognized("登入提示已過期，沒有確認。")

                fresh()
                if calendar is not None:
                    if gauge:
                        self._calendar_stats["tap_pair_over_8s"] = time.monotonic()-previous.captured > 8
                    self._calendar_stats["tap_pair"] = True
                    state.setdefault("login_checks", {}).update(self._calendar_stats)
                state["login_probe"] = "ack"
                reply = self.phone.login_tap(kind, frame=frame, before_input=fresh)
                seq = reply.get("seq") if isinstance(reply, dict) else None
                if type(seq) is not int or seq != frame.seq+1:
                    break
                self.sequence = seq
                submitted = True
                last = previous = None
                self.pause(1.3)
            else:
                if calendar is not None and kind == "tap_wait":
                    last = previous = None
                else:
                    last, previous = pair, frame
                state["login_probe"] = kind
                if not pair_fresh or kind == "tap_wait":
                    self.pause(.35)
        else:
            state["login_probe"] = "timeout"
        raise Unrecognized("未能確認原機的登入提示，已停止操作。")

    def bind(self):
        self.pause(2)
        home_only = getattr(self.runner, "recheck_home", False) is True
        resume_login = getattr(self.runner, "resume_login", False) is True
        first = None
        if resume_login and not home_only:
            raise Unrecognized("未能核對原機登入授權，沒有操作。")
        if home_only:
            from .vmos_runtime import _confirmed_transfer
            previous = getattr(self.runner, "recheck_transfer", None)
            lease = self.rental.lease
            if not (type(previous) is str and previous and self.rental.t.pool
                    and self.runner.vmos_transfer is False and self.runner.vmos_download is False
                    and _confirmed_transfer(lease) and not lease.get("imported")
                    and lease.get("verified", False) is False and self.phone.screen_log is None
                    and isinstance(self.identity, V08Identity) and self.identity.raw == bytes(self.rental.t.signature or b"")):
                raise Unrecognized("未能核對原機的引繼、下載或角色紀錄，沒有操作。")
            self.rental.update()
            if resume_login:
                first = self._resume_login()
        else:
            self._prepare_login()
        enrolled = self.identity is not None
        tag, first, fresh = self.home_pair(first, native_only=home_only)
        if not enrolled:
            tenant = self.rental.t
            if tenant.character:
                self.check_first_name(tag, first, fresh)
            elif not tenant.confirmed_personal_transfer or tenant.signature:
                raise Unrecognized("未能核對引繼完成紀錄，沒有綁定角色。")
        self.identity = tag
        self.rental.update()
        if not enrolled:
            _, _, fresh = self.home_pair(retry=False)
        if self.runner.tenant.pool:
            self.rental.update(verified=True, event="已核對還原後的角色名牌")
        if memory := getattr(self.runner, "memory", None):
            memory.signature = tag.raw
        self.remember(fresh)

    def remember(self, frame):
        first = not self.images
        self.menu_session.observed("home")
        self.menu_session.progress()
        self.images = [frame.image]
        self.at = stamp()
        self.window.reset(time.monotonic())
        if first:
            self.update("已核對 VMOS 專屬角色首頁。", phase="login")

    @property
    def navigation_deadline(self):
        lease = getattr(getattr(self, "args", None), "vmos_until", float("inf"))
        if isinstance(getattr(self, "guard", None), SessionGuard):
            return min(lease, self.guard.begin + self.guard.seconds)
        return lease

    def _check_menu(self, frame):
        self.check()
        if frame.seq != self.sequence:
            raise NavigationIncomplete("選單畫面已改變，沒有操作。")

    def menu(self, frame, *, goal, options, phase="sync", rows=None, event=None):
        self._check_menu(frame)
        log = getattr(getattr(self, "runner", None), "screen_log", None)
        session = self.menu_session
        deadline = self.navigation_deadline
        decision = session.read(frame.image, goal=goal, options=options, seq=frame.seq, at=frame.captured,
                                phase=phase, last_action=self.last_action, memory=getattr(self, "memory", None),
                                screen_log=log, reader=read_menu, deadline=deadline, rows=rows, event=event)
        self.check()
        if decision.choice == "unknown":
            advice = session.review()
            self.check()
            if advice.choice == "finish" and "home" in options:
                return Decision("home", 1, 0, None)
            if advice.choice not in ("wait", "finish"):
                fresh = self.capture()
                self._check_menu(fresh)
                action = session.ground(advice, fresh.image, seq=fresh.seq, at=fresh.captured)
                if action:
                    self._act(fresh, device_action(action), self.menu_max_age, session.expires_at)
                    session.acknowledge(advice)
                    self.last_action = advice.choice
            return WAIT
        if decision.choice == "stop" or decision.choice != "wait" and decision.choice not in options:
            raise UnsafeMenu("遊戲畫面需要核對，沒有操作。")
        if decision.choice != "wait":
            if phase == "menu":
                session.observed(decision.choice)
            elif phase == "home":
                session.observed("home")
            if log and not session.pending:
                log.known()
        return decision

    def _tap_menu(self, frame, decision):
        fresh = self.capture()
        self._check_menu(fresh)
        self.tap(fresh, point(decision), max_age=self.menu_max_age - (fresh.captured - frame.captured))

    def _ready(self, frame, goal, options, *, phase, timeout):
        deadline = self.navigation_deadline
        while time.monotonic() < deadline:
            if frame is None or time.monotonic() - frame.captured > self.menu_max_age:
                frame = self.capture()
            decision = self.menu(frame, goal=goal, options=options, phase=phase)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if decision.choice != "wait":
                return frame, decision
            self.pause(min(1 + self.menu_session.duplicates // 3, 3, remaining))
            frame = None
        raise NavigationIncomplete(timeout)

    def login(self):
        self.pause(2)
        frame = self.capture()
        frame, decision = self._ready(frame, "Reach the game home lobby. Stay there if already at home.",
                                      _RETURN, phase="menu", timeout="遊戲首頁仍在載入，已結束今次同步。")
        if decision.choice == "home":
            self.remember(frame)
            return
        self.rental.update()
        try:
            self._tap_menu(frame, decision)
        except StaleTap as exc:
            if log := getattr(getattr(self, "runner", None), "screen_log", None):
                log.failure("return_home", "stale", elapsed_ms=exc.elapsed_ms)
            raise NavigationIncomplete("已核對的選單畫面逾時，沒有點擊首頁。") from None
        self.menu_session.sent(decision.choice, "home")
        self.last_action = "home"
        self.confirm_return()

    def confirm_return(self):
        frame, _ = self._ready(None, "Observe the return to the game home lobby.", {"home": _LOBBY},
                               phase="return_home", timeout="仍在返回遊戲首頁，沒有重送點擊。")
        self.remember(frame)

    def session(self):
        if self.enrol is not None:
            self.bind()
        else:
            self.login()
        if self.events_only:
            try:
                self.scan()
            except UnsafeMenu:
                self._scan_failure("unconfirmed_input")
                raise
            except Unrecognized:
                timed_out = time.monotonic() >= self.navigation_deadline
                self._scan_failure("timeout" if timed_out else "menu_unverified")
                self.scan_error = "活動掃描已達工作時限。" if timed_out else "未完成活動探索。"
            if self.scan_error:
                self.update(self.scan_error, tone="warn")
        return 1

    @property
    def prior_activities(self):
        prior = self.runner.tenant.activities
        return prior if isinstance(prior, dict) and prior.get("build") == self.memory.version else {}

    def checkpoint_scan(self):
        runner = self.runner
        with transaction.atomic():
            tenant = Tenant.objects.select_for_update().only("handover").get(pk=runner.tenant.pk)
            if tenant.removing or not Job.objects.select_for_update().filter(
                pk=runner.job_id, tenant=tenant, execution=runner.execution, active=True, action="events"
            ).exists():
                raise Unrecognized("活動掃描工作已失效。")
            tenant.activities = self.activities
            tenant.save(update_fields=["activities"])
        runner.tenant.activities = self.activities
        runner._visit_result(self)

    def scan(self):
        from .vmos_scan import scan
        scan(self)

    def read(self):
        if not self.images:
            raise Unrecognized("未確認角色首頁。")
        return readings(self.images[0])
