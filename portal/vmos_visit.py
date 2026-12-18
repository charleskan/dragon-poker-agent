"""VMOS handoff and resume with bounded, verified UI operations."""
import asyncio
from base64 import b64encode
from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
import secrets
import time

from django.db import connections, transaction

from drapo.discovery import ACTIVITY_WORDS, BANNED, ENTRANCE, dungeon_entrance
from drapo.jev_screen import _still
from drapo.registration import Unrecognized, clean, recognize, title
from drapo.stream import SessionGuard
from .cloud_visit import CloudVisit
from .game import read_rows, stamp
from .menus import Labels, UnsafeMenu
from .models import Job
from .transfer_screen import Page, UNKNOWN, rectangles
from .vmos_events import banner_layout, banner_rows
from .vmos_tiers import TIER_OFFSET, detail_button, detail_rows, difficulty_rows
from .vmos_panels import BUTTONS, download_point, feature, name_strip, same, seen
from .vmos_route import MENU_MAX_AGE, NavigationIncomplete, V08Identity, identify, readings
from .vmos_transfer import Transfer, transfer_title
from .vmos_update import check_prompt, UpdateRequired


SPECIAL = (266, 966)
HOME = (44, 1145)
# V08's ホーム label sits below the generic footer OCR region. The same
# public button fingerprint matches the 4.13 and 4.14 menus.
_HOME_ICON = (163, 92, 91, 70,
              "50a25fa1738173117a345a7412c0138300323ca45408e403a33ec060ded97382"
              "a04ca05e8c3e8c4a844ba58ba532cc7c9e0dc212a2f41bec58c13f1f00208c21")


# Special menus can place the same Home button 14 px higher.
_EVENT_HOME = (162, 90, 91, 71,
               "51a257a0735172155a245a6412c2138340b23c8c410aa413a73ec060fedd6382"
               "a05c805c8c2e8c4a845ba503c530cc7cae0dc2503ef419e858413f1f00208c65")


def _no_fields(image):
    if rectangles(image):
        raise UnsafeMenu("仍有遊戲輸入欄，請直接在原機處理。")


def _blocked(image):
    _no_fields(image)
    return any(seen(image, cue) for cue in (*BUTTONS, "depart", "depart_414"))


def _event_footer(image):
    return (image.shape == (1200, 540, 3)
            and (same(feature(image[1130:1163, 11:77]), _HOME_ICON)
                 or same(feature(image[1116:1149, 11:77]), _EVENT_HOME))
            and not seen(image, "home") and not _blocked(image))


def event_menu(image):
    """Recover only the kind of menu. Home needs no event name, expiry or cost."""
    if not _event_footer(image):
        return None
    try:
        # Keep the public UI and payment/credential checks in a single pass.
        rows = Labels(image, recognize(image)).clear
        if any(270 <= r["x"] <= 291 and 256 < r["y"] < 952 and title(r) for r in rows):
            return "difficulty"
        if detail_button(image):
            return "collab"
        if any(ENTRANCE.fullmatch(r["text"]) for r in rows):
            dungeon_entrance(image, rows)
            return "collab"
        if (any(105 <= r["y"] < 988 and not BANNED.search(r["text"])
                and (ACTIVITY_WORDS.search(r["text"]) or "イベントダンジョン" in r["text"])
                for r in rows) or banner_layout(image)):
            return "event_list"
    except UnsafeMenu:
        raise
    except Unrecognized:
        return None


def _same_event_menu(first, follow):
    """The event page was already identified. Recheck the current control and scene."""
    return _event_footer(follow) and _still(first, follow, None)


@dataclass(frozen=True)
class _EventEntry:
    """A local read of one public navigation control. No stage or departure action."""
    cue: str
    action: str
    target: tuple
    event: tuple
    heading: tuple
    button: tuple
    labels: Labels = field(compare=False, repr=False)


class VmosLabels(Labels):
    def home(self):
        if seen(self.image, "home"):
            return {"dungeon": (88, 966), "special": SPECIAL, "cards": (225, 1145)}
        return super().home()

    def _heading(self, cue, jp, point=None):
        if cue == "event_list":
            rows = [r for r in self.clear if 50 <= point[1] + 96 - r["y"] <= 86
                    and 100 <= r["x"] < 300 and jp in r["text"]]
        else:
            rows = [r for r in self.clear if 100 <= r["y"] < 254 and jp in r["text"]]
        if len(rows) == 1:
            row, = rows
            name = re.split(r"ダン[ジシ]ョン", row["text"])[-1].strip("・！!")
            if name == jp:
                return row["x"], row["y"], row["w"], row["h"]

    def event_page(self, cue, context):
        if cue == "collab":
            return bool(context and self._heading(cue, context))
        return super().event_page(cue, context)

    def event(self, jp, until, context):
        # Reuse the dated, unique banner and red ダンジョンへ checks from Labels.
        link = super().event(jp, until, context)
        if not link:
            return None
        heading = self._heading(link.cue, jp, link.target)
        if not heading:
            return None
        button = ()
        if link.cue == "collab":
            controls = [r for r in self.clear if ENTRANCE.fullmatch(r["text"])]
            if len(controls) != 1:
                return None
            row, = controls
            button = row["text"], row["x"], row["y"], row["w"], row["h"]
        return _EventEntry(link.cue, link.action, link.target, (jp, until), heading, button, self)


def _event_labels(image, rows, cue):
    """Only read local banner/tier crops on an unobstructed, recognized Special menu."""
    if not _event_footer(image):
        if cue == "difficulty":
            raise Unrecognized("未能核對活動難度頁。")
        return VmosLabels(image, rows)
    labels = VmosLabels(image, rows)
    if cue == "difficulty":
        # A red cost can look like another valid number in a full-page read.
        # Only a cross-checked local line can provide a playable cost.
        rows = [r for r in rows if not (r["x"] > 265 and
                any(abs(r["y"] - 333 - 115*i) < 8 for i in range(6)))]
        labels = VmosLabels(image, rows)
    read = {"event_list": banner_rows, "collab": detail_rows, "difficulty": difficulty_rows}[cue]
    extra = read(image)
    if not extra:
        return labels
    # Whole-page OCR can split the same label into several fragments. Keep
    # unrelated rows (including restrictions) and replace just the read lines.
    others = [r for r in rows if not any(abs(r["y"] - e["y"]) < 12 and
              r["x"] < e["x"] + e["w"] and r["x"] + r["w"] > e["x"] for e in extra)]
    return VmosLabels(image, others + extra)


class StaleTap(Unrecognized):
    """The current frame expired before the tap was sent."""

    def __init__(self, age, limit):
        self.elapsed_ms = round(age * 1000)
        super().__init__(f"VMOS 畫面已超過 {limit} 秒，未送出點擊。")


class VmosVisit(CloudVisit):
    menu_max_age = MENU_MAX_AGE
    tier_offset = TIER_OFFSET
    _home_frame = None
    _opened_event = None
    _event_step = None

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

    def _send_menu(self, frame, action):
        self.stable()
        self._act(frame, action, self.menu_max_age)

    def _act(self, frame, action, max_age, until=None):
        def fresh():
            self.check()
            if frame.seq != self.sequence:
                raise Unrecognized("VMOS 畫面序號已改變，未送出點擊。")
            age = time.monotonic() - frame.captured
            if age > max_age:
                raise StaleTap(age, max_age)
            if not age >= 0:
                raise Unrecognized("VMOS 畫面時間無效，未送出點擊。")
            if until is not None and until <= datetime.now(timezone.utc):
                raise Unrecognized("活動已結束，沒有點擊。")

        fresh()
        # V08.act checks device and foreground under its lock before calling fresh again.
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

    def screen(self):
        frame = self.capture()
        _no_fields(frame.image)
        # A full home contains a shop shortcut. Verify the three known home
        # controls directly, without OCR of account data or promotional banners.
        rows = [] if seen(frame.image, "home") else recognize(frame.image)
        stage = getattr(self, "scan_stage", None)
        if stage in ("event_list", "collab", "difficulty"):
            return frame, _event_labels(frame.image, rows, stage)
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
        if unknown is None or not _still(unknown.image, im, None):
            return frame, UNKNOWN

        check_prompt(self.phone, self.rental, im)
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
        except StaleTap as exc:
            if log := getattr(self.runner, "screen_log", None):
                phase = "transfer" if transfer_check else "download" if page.kind == "download" else "login"
                log.failure(phase, "stale", elapsed_ms=exc.elapsed_ms)
            raise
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

    def home_pair(self, first=None):
        if first is None:
            first = self.capture()
        self.pause(.35)
        second = self.capture()
        if not all(seen(f.image, "home") and not _blocked(f.image) for f in (first, second)):
            raise Unrecognized("請停在指定角色的遊戲首頁。")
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
        event = event_menu(frame.image) if not page and self.identity else None
        if not event and (not page or page[0] not in ("everyone", "stage", "area", "scroll")):
            return None
        tag = self.identity or V08Identity.capture(frame.image)
        self.pause(.4)
        follow = self.capture()
        if not all(tag.owns(f.image) for f in (frame, follow)):
            raise UnsafeMenu("選單或角色已改變。")
        same_page = _same_event_menu(frame.image, follow.image) if event else identify(follow.image) == page
        if not same_page:
            if self.enrol is None:
                self._unresolved_menu(follow, "menu_changed")
            raise Unrecognized("選單或角色已改變。")
        self.rental.update()
        try:
            self.tap(follow, HOME, max_age=self.menu_max_age)
        except StaleTap as exc:
            if self.enrol is not None or self.identity is None:
                raise
            if log := getattr(getattr(self, "runner", None), "screen_log", None):
                log.failure("return_home", "stale", elapsed_ms=exc.elapsed_ms)
            raise NavigationIncomplete("已核對的選單畫面逾時，沒有點擊首頁。") from None
        if event:
            self._event_step = (event, "home", "home")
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
        self.remember(fresh)

    def _confirm_event_step(self, cue):
        """Consume one acknowledged step after the destination and role agree on both frames."""
        step, self._event_step = self._event_step, None
        if step and step[2] == cue:
            self.memory.record(*step)

    def remember(self, frame):
        first = not self.images
        self._home_frame = frame
        self.images = [frame.image]
        self.at = stamp()
        self.window.reset(time.monotonic())
        if first:
            self.update("已核對 VMOS 專屬角色首頁。", phase="login")

    def _unresolved_menu(self, frame, reason):
        """Before any input, a verified game menu can end just this job."""
        image = self._menu_preview(frame)
        if log := getattr(getattr(self, "runner", None), "screen_log", None):
            log.failure("return_home", reason, image=image)
        if image is not None:
            raise NavigationIncomplete("未能核對先前的活動選單，沒有操作。")
        raise Unrecognized("未能核對先前的遊戲畫面，沒有操作。")

    def _resume_event(self, first):
        # A prior event page is gameplay. Advice can request one fresh local read.
        from .vmos_unknown import consult
        self.pause(.4)
        follow = self.capture()
        log = getattr(getattr(self, "runner", None), "screen_log", None)
        decision = consult(self.phone, follow, self.identity, log, phase="return_home",
                           previous=first.image, elapsed_ms=round(1000 * (follow.captured - first.captured)))
        if decision == "unknown":
            self._unresolved_menu(follow, "menu_unverified")
        if decision != "wait":
            raise UnsafeMenu("未能核對先前的活動選單，沒有操作。")
        fresh = self.capture()
        if not seen(fresh.image, "home") and not self.return_from_menu(fresh):
            self._unresolved_menu(fresh, "menu_unverified")

    def login(self):
        self.pause(2)
        first = self.capture()
        if not seen(first.image, "home"):
            if not self.return_from_menu(first):
                if self.identity and _event_footer(first.image):
                    self._resume_event(first)
                else:
                    self.advance()
            first = None
        _, _, fresh = self.home_pair(first)
        self._confirm_event_step("home")
        self.remember(fresh)

    def confirm_home(self, frame, labels):
        _, _, fresh = self.home_pair(frame)
        self.memory.observe("home")
        self.remember(fresh)

    def open_special(self):
        # The confirmed pair already matched the two dungeon buttons, Cards
        # and the role. A rotating banner cannot invalidate these local cues.
        frame, self._home_frame = self._home_frame, None
        if frame is None:
            raise Unrecognized("未能確認角色首頁，沒有開啟活動。")
        self._opened_event = None
        self.tap(frame, SPECIAL, max_age=self.menu_max_age)
        self._event_step = ("home", "special", "event_list")
        self.pause(2)

    def move_verified(self, frame, menu):
        stage = getattr(self, "scan_stage", None)
        if stage not in ("event_list", "collab", "difficulty") and not isinstance(menu, _EventEntry):
            return super().move_verified(frame, menu)
        if (not isinstance(menu, _EventEntry) or menu.cue != stage or frame.image is not menu.labels.image
                or (menu.cue, menu.action) not in (("event_list", "collab"), ("collab", "difficulty"))
                or (stage == "collab" and self._opened_event != menu.event)
                or frame.seq != self.sequence or frame.captured is None
                or not 0 <= time.monotonic() - frame.captured <= self.menu_max_age):
            raise Unrecognized("未能核對活動入口，沒有點擊。")

        def verify_page(f):
            if not self.identity.owns(f.image):
                raise UnsafeMenu("無法核對活動所屬角色。")
            if not _event_footer(f.image):
                raise Unrecognized("未能核對活動選單或首頁按鈕。")

        jp, until = menu.event
        verify_page(frame)
        self.note(frame, stage, (menu.action, *menu.target))
        self.pause(.35)
        follow, labels = self.screen()
        verify_page(follow)
        current = labels.event(jp, until, jp + until)
        expires = datetime.fromisoformat(until)
        if current != menu or expires <= datetime.now(timezone.utc):
            # No entry tap has been attempted. Only a separately verified Home
            # action is safe when the same event's control has moved or vanished.
            if ((current and current.cue == stage) or
                    (stage == "collab" and labels.event_page(stage, jp))):
                self._scan_failure("menu_changed")
                self.return_from_event(follow, labels, stage, jp)
                self.scan_home = True
            raise Unrecognized("選單已變更，沒有繼續操作。")
        self.note(follow, stage, (menu.action, *menu.target))
        self.stable()
        self._confirm_event_step(stage)
        self.tap(follow, current.target, max_age=self.menu_max_age, until=expires)
        self._event_step = (stage, menu.action, menu.action)
        self._opened_event = menu.event if stage == "event_list" else None
        self.last_action = menu.action
        self.window.reset(time.monotonic())
        self.pause(2)

    def return_from_event(self, frame, labels, cue, context):
        # scan() already identified this page and checked the event it was reading.
        if not self.identity.owns(frame.image):
            raise UnsafeMenu("無法核對活動所屬角色。")
        if labels.image is not frame.image or not _event_footer(frame.image):
            raise Unrecognized("未能核對活動選單或首頁按鈕。")
        self.pause(.35)
        follow = self.capture()
        if not self.identity.owns(follow.image):
            raise UnsafeMenu("無法核對活動所屬角色。")
        if not _same_event_menu(frame.image, follow.image):
            raise Unrecognized("選單已變更，沒有繼續操作。")
        self._confirm_event_step(cue)
        self.memory.observe(cue)
        self.tap(follow, HOME, max_age=self.menu_max_age)
        self.pause(2)
        _, _, fresh = self.home_pair()
        self.memory.record(cue, "home", "home")
        self.remember(fresh)

    def read_home(self, image):
        return readings(image)
