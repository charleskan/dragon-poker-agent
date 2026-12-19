"""VMOS handoff and resume with bounded, verified UI operations."""
import asyncio
from base64 import b64encode
from datetime import datetime, timezone
import secrets
import time

from django.db import connections, transaction

from drapo.jev_screen import _gesture, _still
from drapo.registration import Unrecognized, clean, title
from drapo.stream import SessionGuard
from drapo.vision_agent import GESTURES
from .cloud_visit import CloudVisit
from .game import read_rows, stamp
from .jev_menu import point, read_menu
from .menu_session import MenuSession, STEP_LIMIT, WAIT, _masked, device_action
from .menus import Labels, UnsafeMenu
from .models import Job
from .transfer_screen import Page, UNKNOWN, rectangles
from .vmos_events import banner_rows
from .vmos_tiers import detail_rows, difficulty_rows, without_prices
from .vmos_panels import BUTTONS, name_strip, seen
from .vmos_route import MENU_MAX_AGE, NavigationIncomplete, V08Identity, identify, readings
from .vmos_transfer import Transfer, transfer_title
from .vmos_unknown import keyboard_hidden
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


def _no_fields(image):
    if rectangles(image):
        raise UnsafeMenu("仍有遊戲輸入欄，請直接在原機處理。")


def _blocked(image):
    _no_fields(image)
    return any(seen(image, cue) for cue in (*BUTTONS, "depart", "depart_414"))


def _event_labels(image, rows, cue):
    """Anchor the independent reads to the current labels, never a saved row number."""
    _no_fields(image)
    labels = Labels(image, rows)
    if cue == "difficulty":
        rows = without_prices(rows)
        labels = Labels(image, rows)
        extra = difficulty_rows(image, labels.clear)
        for line in extra:
            if title(line) and any(title(r) and title(r) != title(line) and abs(r["y"] - line["y"]) < 12
                                   for r in labels.clear):
                raise Unrecognized("難度名稱與局部讀數不符，沒有選擇關卡。")
    else:
        extra = (banner_rows if cue == "event_list" else detail_rows)(image)
    if not extra:
        return labels
    # Whole-page OCR can split the same label into several fragments. Keep
    # unrelated rows (including restrictions) and replace just the read lines.
    others = [r for r in rows if not any(abs(r["y"] - e["y"]) < 12 and
              r["x"] < e["x"] + e["w"] and r["x"] + r["w"] > e["x"] for e in extra)]
    return Labels(image, others + extra)


class StaleTap(Unrecognized):
    """The current frame expired before the tap was sent."""

    def __init__(self, age, limit):
        self.elapsed_ms = round(age * 1000)
        super().__init__(f"VMOS 畫面已超過 {limit} 秒，未送出點擊。")


class VmosVisit(CloudVisit):
    menu_max_age = MENU_MAX_AGE
    _home_frame = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.menu_session = MenuSession(clock=lambda: time.monotonic())

    async def __call__(self, phone, args, stop):
        budget = min(2200 if self.enrol is not None else 820, args.vmos_until - time.monotonic())
        self.guard = SessionGuard(stop, budget)
        self.cancel, self.phone, self.args = stop, phone, args
        self.sequence = None
        self.deck, self.sp = [], None
        return await asyncio.to_thread(self._run)

    def _run(self):
        try:
            if self.enrol is not None and getattr(self.runner, "run_after_link", False):
                # A queued departure needs the confirmed lobby, not a detour
                # through deck or event menus that may leave the home screen.
                self.bind()
                self.incomplete = True
                return 1
            return self.session()
        finally:
            connections.close_all()

    def _act(self, frame, action, max_age, until=None):
        def fresh():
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

        fresh()
        # V08.act checks device and foreground under its lock before calling fresh again.
        reply = self.phone.act(action, frame=frame, before_input=fresh)
        seq = reply.get("seq") if isinstance(reply, dict) else None
        if type(seq) is not int or seq != frame.seq + 1:
            raise UnsafeMenu("未收到 VMOS 操作確認，沒有重送。")
        self.sequence = seq

    def drag(self, frame, decision, *, max_age=MENU_MAX_AGE, until=None):
        self._act(frame, _gesture(frame, decision.box, "scroll"), max_age, until)
        self.pause(1.3)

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
        """Only the pre-transfer title needs to settle before model inspection."""
        im = frame.image
        if rectangles(im):
            raise Unrecognized("仍有遊戲輸入欄，請直接在原機處理。")
        if not before_transfer:
            lease = self.rental.lease
            public = lease.get("transfer_confirmed") and lease.get("restored") and not lease.get("imported")
            if seen(im, "download"):
                if not public or not self.runner.vmos_download or lease.get("download_sent"):
                    if log := getattr(self.runner, "screen_log", None):
                        log.known()
                    raise Unrecognized("無法確認新的下載授權，沒有重送。")
            elif seen(im, "home") and not _blocked(im):
                return frame, Page("home")
            elif seen(im, "title") or transfer_title(im):
                return frame, Page("title", BUTTONS["title"])
        elif unknown is None or not _still(unknown.image, im, None):
            return frame, UNKNOWN

        check_prompt(self.phone, self.rental, im)
        if not before_transfer and not public:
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
        """Record only a bounded action and outcome, including denied or unacknowledged inputs."""
        outcome = "rejected"
        try:
            self.check()
            if transfer_check:
                transfer_check()
            else:
                self._authorize_prompt(page.kind, sent)
            outcome = "failed"
            if gesture := getattr(page, "gesture", None):
                original = self.menu_session.frames[-1]
                self._act(frame, device_action(gesture), MENU_MAX_AGE - (frame.captured - original.at))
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
        """Deduplicate local prompts by kind and model observations by their masked image."""
        sent = set()
        end = min(self.args.vmos_until, time.monotonic() + 1200)
        session = self.menu_session
        session.reset()
        previous = None
        lease = self.rental.lease
        resuming_download = lease.get("download_sent") and not lease.get("verified") and not self.identity
        unknown_since = time.monotonic()
        while time.monotonic() < end:
            deadline = min(end, unknown_since + (420 if resuming_download or "download" in sent else 55))
            frame, first = first if first is not None else self.capture(), None
            if self.enrol is None and self.identity and self.identity.owns(frame.image) and not _blocked(frame.image):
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
            # A model target already passed the post-response fresh-frame check.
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
            unknown_since = time.monotonic()
        raise Unrecognized("VMOS 遊戲載入已達等候上限。")

    def confirm_tag(self, tag):
        """A first registration can require the assigned player to transcribe the actual HUD.

        This is never called for replacements or for any subsequent operation.
        The strip is removed when the worker consumes the response or loses its lease.
        """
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

    def home_pair(self, first=None):
        if first is None:
            first = self.capture()
        self.pause(.35)
        second = self.capture()
        for f in (first, second):
            if _blocked(f.image):
                raise Unrecognized("遊戲首頁仍有其他前景，未完成綁定。")
            if not seen(f.image, "home"):
                # A changed lobby layout can still be verified independently of the agent.
                if not keyboard_hidden(self.phone):
                    raise UnsafeMenu("未能確認鍵盤已關閉。")
                result = read_menu(_masked(f.image), goal="Verify the unobstructed home lobby.",
                                   options={"home": _LOBBY}, screen_log=getattr(self.runner, "screen_log", None))
                if result.choice != "home":
                    raise Unrecognized("未能確認遊戲首頁，未完成綁定。")
        tag = self.identity or V08Identity.capture(first.image)
        if not all(tag.owns(f.image) for f in (first, second)):
            raise UnsafeMenu("角色畫面與原有登記不符，沒有繼續。")
        return tag, first, second

    def check_first_name(self, tag, first, second):
        """Read only the name strip. OCR failure still needs explicit owner verification."""
        expected = clean(self.character)
        try:
            if expected and all(clean(read_rows([name_strip(f.image)])[0]) == expected for f in (first, second)):
                return
        except Unrecognized:
            self.check()
        self.confirm_tag(tag)

    def return_from_menu(self, frame):
        """An interrupted visit may have left the role on a known dungeon menu."""
        page = identify(frame.image)
        if not page or page[0] not in ("everyone", "stage", "area", "scroll"):
            return None
        tag = self.identity or V08Identity.capture(frame.image)
        self.pause(.4)
        follow = self.capture()
        if not all(tag.owns(f.image) for f in (frame, follow)):
            raise UnsafeMenu("選單或角色已改變。")
        if identify(follow.image) != page:
            raise Unrecognized("選單或角色已改變。")
        self.rental.update()
        self.tap(follow, (44, 1145), max_age=self.menu_max_age)
        self.pause(2)
        return tag

    def bind(self):
        self.pause(2)
        lease = self.rental.lease
        delegated = "grant" in lease or bool(self.rental.t.pool)
        resume = bool(lease.get("imported") or lease.get("transfer_sent"))
        automatic = self.runner.vmos_transfer
        menu_tag = None
        if resume:
            # The imported or previously submitted role must never see a new
            # credential challenge, even after a lost worker acknowledgement.
            menu_tag = self.return_from_menu(self.capture())
        elif automatic:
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
                self.advance()
            except UpdateRequired:
                raise
            except Unrecognized:
                self.check()
                if delegated or resume:
                    raise
                self.runner.vmos_download = False
                self.manual("已停止自動操作。請直接進入已引繼角色的首頁。")
        tag, first, second = self.home_pair()
        if menu_tag and not all(menu_tag.owns(f.image) for f in (first, second)):
            raise UnsafeMenu("返回首頁後角色已改變，沒有綁定。")
        if self.identity is None:
            # An alias labels the account only. Trust the HUD after the game
            # confirmed this owner's transfer, then pin it across both pairs.
            tenant = self.rental.t
            if tenant.character:
                self.check_first_name(tag, first, second)
            elif not tenant.confirmed_personal_transfer or tenant.signature:
                raise Unrecognized("未能核對引繼完成紀錄，沒有綁定角色。")
        self.identity = tag
        self.rental.update()
        _, _, fresh = self.home_pair()
        if self.runner.tenant.pool:
            self.rental.update(verified=True, event="已核對還原後的角色名牌")
        if memory := getattr(self.runner, "memory", None):
            memory.signature = tag.raw
        self.remember(fresh)

    def remember(self, frame):
        first = not self.images
        self.menu_session.observed("home")
        self.menu_session.progress()
        self._home_frame = frame
        self.images = [frame.image]
        self.at = stamp()
        self.window.reset(time.monotonic())
        if first:
            self.update("已核對 VMOS 專屬角色首頁。", phase="login")

    def _check_menu(self, frame):
        self.check()
        if frame.seq != self.sequence:
            raise NavigationIncomplete("選單畫面已改變，沒有操作。")
        if not self.identity or not self.identity.owns(frame.image):
            self.menu_session.reset()
            raise UnsafeMenu("角色畫面與原有登記不符，沒有繼續。")
        if not keyboard_hidden(self.phone):
            self.menu_session.reset()
            raise UnsafeMenu("未能確認鍵盤已關閉，沒有傳送畫面。")

    def menu(self, frame, *, goal, options, phase="sync", rows=None, event=None):
        """A recovered action only requests another observation from the same caller."""
        self._check_menu(frame)
        log = getattr(getattr(self, "runner", None), "screen_log", None)
        session = self.menu_session
        deadline = self.guard.begin + self.guard.seconds if isinstance(self.guard, SessionGuard) else None
        decision = session.read(frame.image, goal=goal, options=options, seq=frame.seq, at=frame.captured,
                                phase=phase, last_action=self.last_action, memory=getattr(self, "memory", None),
                                screen_log=log, reader=read_menu, deadline=deadline, rows=rows, event=event)
        self.check()
        if decision.choice == "unknown":
            advice = session.review()
            self.check()
            if advice.choice != "wait":
                fresh = self.capture()
                self._check_menu(fresh)
                action = session.ground(advice, fresh.image, seq=fresh.seq, at=fresh.captured)
                if action:
                    age = self.menu_max_age - (fresh.captured - frame.captured)
                    self._act(fresh, device_action(action), age, session.expires_at)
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
        _masked(fresh.image)
        if not _still(frame.image, fresh.image, decision.box):
            raise NavigationIncomplete("選單已變更，沒有繼續操作。")
        self.tap(fresh, point(decision), max_age=self.menu_max_age - (fresh.captured - frame.captured))

    def _ready(self, frame, goal, options, *, phase, timeout):
        deadline = time.monotonic() + STEP_LIMIT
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
        if not self.identity or not self.identity.owns(frame.image):
            # Credentials, notices and resource downloads stay on the login path.
            frame = self.advance(frame)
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

    def open_special(self):
        frame, self._home_frame = self._home_frame, None
        if frame is None:
            raise NavigationIncomplete("未能確認角色首頁，沒有開啟活動。")
        frame, decision = self._ready(
            frame, "Reach the lobby with Special enabled. Return control before pressing it.",
            {"special": ("The home lobby with the Special dungeon button enabled.", "the Special dungeon button")},
            phase="home", timeout="特別地下城按鈕仍未就緒，沒有點擊。")
        self._tap_menu(frame, decision)
        self.last_action = "special"
        self.menu_session.sent("home", "special")

    def inventory(self):
        from .vmos_inventory import inventory
        inventory(self)

    def scan(self):
        from .vmos_scan import scan
        scan(self)

    def read_home(self, image):
        return readings(image)
