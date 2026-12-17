"""VMOS handoff and resume with bounded, verified UI operations."""
import asyncio
from base64 import b64encode
import secrets
import time

from django.db import connections, transaction

from drapo.jev_screen import _still
from drapo.registration import Unrecognized, clean, recognize
from drapo.stream import SessionGuard, require_foreground
from .cloud_visit import CloudVisit
from .game import read_rows, stamp
from .menus import Labels
from .models import Job
from .transfer_screen import Page, UNKNOWN, rectangles
from .vmos_panels import BUTTONS, download_point, header_image, name_strip, seen
from .vmos_route import V08Identity, fraction, identify
from .vmos_transfer import Transfer, transfer_title
from .vmos_update import mandatory_update, update_game


class VmosLabels(Labels):
    def home(self):
        if seen(self.image, "home"):
            return {"dungeon": (88, 966), "special": (266, 966), "cards": (225, 1145)}
        return super().home()


class VmosVisit(CloudVisit):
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

    def tap(self, frame, point):
        def fresh():
            self.check()
            if frame.seq != self.sequence or not 0 <= time.monotonic() - frame.captured <= 8:
                raise Unrecognized("未確認 VMOS 目前的按鈕，已停止。")

        if not point or not (0 <= point[0] < 540 and 0 <= point[1] < 1200):
            raise Unrecognized("未確認 VMOS 目前的按鈕，已停止。")
        fresh()
        require_foreground(self.phone)
        fresh()
        reply = self.phone.act(dict(op="tap", x=2*point[0], y=2*point[1]), frame=frame, before_input=fresh)
        seq = reply.get("seq") if isinstance(reply, dict) else None
        if type(seq) is not int or seq != frame.seq + 1:
            raise Unrecognized("未收到 VMOS 操作確認，沒有重送。")
        self.sequence = seq
        self.pause(1.3)

    def screen(self):
        frame = self.capture()
        # A full home contains a shop shortcut. Verify the three known home
        # controls directly, without OCR of account data or promotional banners.
        rows = [] if seen(frame.image, "home") else recognize(frame.image)
        return frame, VmosLabels(frame.image, rows)

    def manual(self, reason):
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
        """Local cues take priority. Only stable, field-free unknowns can reach the model."""
        im = frame.image
        if not before_transfer and seen(im, "home"):
            return frame, Page("home")
        if rectangles(im):
            raise Unrecognized("仍有遊戲輸入欄，請直接在原機處理。")
        if not before_transfer:
            matches = [kind for kind in BUTTONS if seen(im, kind)]
            if len(matches) > 1:
                return frame, Page("wait")
            if matches:
                kind, = matches
                point = download_point(im) if kind == "download" else BUTTONS[kind]
                return frame, Page(kind, point) if point else Page("wait")
            if transfer_title(im):
                return frame, Page("title", BUTTONS["title"])
            if mandatory_update(im):
                return frame, Page("update")
        if unknown is None or not _still(unknown.image, im, None):
            return frame, UNKNOWN

        from .vmos_fallback import decide
        self.check()
        if time.monotonic() >= deadline:
            raise Unrecognized("已達登入畫面核對時限。")
        proposal = decide(self, frame, before_transfer=before_transfer)
        allowed = ("transfer",) if before_transfer else ("notice", "download")
        try:
            self.check()
            if time.monotonic() >= deadline:
                raise Unrecognized("已達登入畫面核對時限。")
            if proposal.kind == "wait":
                return frame, Page("wait")
            if (proposal.kind not in allowed or not proposal.point or proposal.frame is None
                    or proposal.frame.seq != frame.seq + 1 or proposal.frame.seq != self.sequence):
                raise Unrecognized("未能核對登入畫面，沒有操作。")
        except Unrecognized:
            if proposal.kind in ("transfer", "notice", "download"):
                self._outcome(proposal.kind, "rejected")
            raise
        return proposal.frame, Page(proposal.kind, proposal.point, source="model")

    def _outcome(self, kind, outcome):
        if log := getattr(self.runner, "screen_log", None):
            from drapo.vision_agent import MODEL
            log.decision(model=MODEL, action=kind, outcome=outcome, called=False)

    def _authorize_prompt(self, kind, sent):
        if kind in sent:
            raise Unrecognized("相同提示仍在畫面上，沒有重送。")
        lease = self.rental.lease
        downloaded = lease.get("download_sent") is True
        if kind != "title" and not self.runner.vmos_download and not downloaded:
            raise Unrecognized("登入提示需要管理員核對。")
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
            self.tap(frame, page.target)
            outcome = "executed"
        finally:
            if page.source == "model":
                self._outcome("transfer" if transfer_check else page.kind, outcome)

    def advance(self):
        """Use the same one-shot policy for recognized prompts and model proposals."""
        sent = set()
        end = min(self.args.vmos_until, time.monotonic() + 1200)
        previous = unknown = None
        unknown_since = time.monotonic()
        while time.monotonic() < end:
            deadline = min(end, unknown_since + (420 if "download" in sent else 55))
            frame, page = self.login_state(self.capture(), unknown, deadline)
            unknown = None
            if page.kind in ("unknown", "wait"):
                if time.monotonic() >= deadline:
                    raise Unrecognized("未能核對下一個畫面，請直接在 VMOSCloud 查看原機。")
                if page.kind == "unknown":
                    unknown = frame
                previous = None
                self.pause(3)
                continue
            kind = page.kind
            if page.source != "model" and (log := getattr(self.runner, "screen_log", None)):
                log.known()
            if kind == "home":
                return
            # A model target already passed the post-response fresh-frame check.
            if page.source != "model" and not (previous and page.matches(previous)):
                previous = page
                self.pause(.6)
                continue
            if kind == "update":
                if kind in sent:
                    raise Unrecognized("相同提示仍在畫面上，沒有重送。")
                update_game(self)
                sent.add(kind)
                sent.discard("title")
                previous = None
                unknown_since = time.monotonic()
                continue
            self.login_tap(frame, page, sent=sent)
            sent.add(kind)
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

    def home_pair(self):
        first = self.capture()
        self.pause(.35)
        second = self.capture()
        if not all(seen(f.image, "home") for f in (first, second)):
            raise Unrecognized("請停在指定角色的遊戲首頁。")
        tag = self.identity or V08Identity.capture(first.image)
        if not all(tag.owns(f.image) for f in (first, second)):
            raise Unrecognized("角色畫面與原有登記不符，沒有繼續。")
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
        if identify(follow.image) != page or not all(tag.owns(f.image) for f in (frame, follow)):
            raise Unrecognized("選單或角色已改變。")
        self.rental.update()
        self.tap(follow, (44, 1145))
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
            except Unrecognized:
                self.check()
                if delegated or resume:
                    raise
                self.runner.vmos_download = False
                self.manual("已停止自動操作。請直接進入已引繼角色的首頁。")
        tag, first, second = self.home_pair()
        if menu_tag and not all(menu_tag.owns(f.image) for f in (first, second)):
            raise Unrecognized("返回首頁後角色已改變，沒有綁定。")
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
        self.remember(fresh)

    def remember(self, frame):
        self.images = [frame.image]
        self.at = stamp()
        self.window.reset(time.monotonic())
        self.update("已核對 VMOS 專屬角色首頁。", phase="login")

    def login(self):
        self.pause(2)
        if not self.return_from_menu(self.capture()):
            self.advance()
        _, _, fresh = self.home_pair()
        self.remember(fresh)

    def read(self):
        if not self.images:
            raise Unrecognized("沒有核對到 VMOS 首頁。")
        raw = self.images
        self.images = [header_image(raw[0])]
        try:
            result = super().read()
        except Unrecognized:
            result = {}
        finally:
            self.images = raw
        value = fraction(raw[0])
        if value:
            result.update(stp=value[0], capacity=value[1])
        if not result:
            raise Unrecognized("VMOS 首頁資料未能辨認。")
        return result
