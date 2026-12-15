"""Bounded, local-only Dragon Poker transfer for the assigned Clousd phone."""

import time

from django.views.decorators.debug import sensitive_variables

from drapo.registration import Unrecognized
from .transfer_screen import INVALID, read

STEPS = {
    "title": "正在核對遊戲標題頁及「機種変更はこちらから」。",
    "form": "已選擇機種変更，正在核對遊戲輸入欄。",
    "input": "請指定持有人在 Drapo Console 輸入引繼 Key 和 Password。",
    "sending": "正在核對專屬手機並送出一次引繼資料。",
    "checking": "已提交遊戲引繼，正在核對結果及角色首頁。",
    "attention": "尚未核對到預期的遊戲畫面，請管理員查看啟動、更新或通知提示。請勿代填引繼資料。",
}
INTERRUPTED = "引繼畫面已改變或操作未獲確認，已停止。請核對裝置，沒有重送。"
EXPIRED = "安裝和引繼共用的 10 分鐘已結束。可沿用同一部手機。"


class Transfer:
    def __init__(self, visit, until, *, now=time.monotonic):
        self.visit = visit
        self.phone = visit.phone
        self.delivery = visit.delivery
        self.now = now
        self.until = until
        self.seq = None
        self.step = None

    def guard(self):
        self.visit.check()
        if self.now() >= self.until:
            raise Unrecognized(EXPIRED)
        if self.phone.name != self.delivery.tenant.device or self.visit.router.agent:
            raise Unrecognized(INVALID)

    def pause(self, delay):
        self.visit.pause(delay)
        self.guard()

    def report(self, step):
        if self.step != step:
            self.step = step
            self.visit.transfer_step(step, STEPS[step])

    def observe(self):
        self.guard()
        self.captured = self.now()
        data = self.phone.call("GET", self.phone.path + "/observe?w=720&ui=1")
        page = read(data)
        if self.seq is not None and data["seq"] != self.seq + 1:
            raise Unrecognized(INTERRUPTED)
        self.seq = data["seq"]
        self.guard()
        if page.kind == "rejected":
            raise Unrecognized("遊戲未接受引繼資料，已停止。請核對舊機上的資料，沒有重送。")
        return page

    def stable(self, expected, *, waiting=False):
        """Use two independent observations, with no intervening control input."""
        start = self.now()
        last = None
        while True:
            page = self.observe()
            if page.kind in expected:
                if last and page.matches(last):
                    return page
                last = page
            else:
                last = None
            if self.now() - start > 18:
                if not waiting:
                    raise Unrecognized(INTERRUPTED)
                self.report("attention")
            self.pause(2.6 if self.step == "attention" else 0.8)

    @sensitive_variables()
    def act(self, command):
        self.delivery.check()
        self.guard()
        if self.now() - self.captured > 8:
            raise Unrecognized(INTERRUPTED)
        result = self.phone.call(
            "POST", self.phone.path + "/act", dict(command, seq=self.seq, settle=True)
        )
        if (
            result.get("ok") is not True
            or type(result.get("seq")) is not int
            or result["seq"] <= self.seq
        ):
            raise Unrecognized(INTERRUPTED)
        self.seq = result["seq"]
        self.pause(1.2)

    def tap(self, point):
        if not point:
            raise Unrecognized(INVALID)
        self.act(dict(op="tap", x=point[0] * 2, y=point[1] * 2))

    def form(self, original, count):
        page = self.stable({"form"})
        if (
            page.source != original.source
            or len(page.fields) != len(original.fields)
            or any(f.filled != (i < count) for i, f in enumerate(page.fields))
        ):
            raise Unrecognized(INTERRUPTED)
        return page

    @sensitive_variables()
    def fill(self, original):
        if not original.target or len(original.fields) != 2 or any(f.filled for f in original.fields):
            raise Unrecognized("未能確認空白引繼欄及送出按鈕。請核對手機，沒有覆寫現有資料。")
        # While the player types in the console the worker takes no observations.
        values = self.delivery.receive(self.until, self.pause, lambda: self.report("input"))
        try:
            self.report("sending")
            page = self.form(original, 0)
            if not original.matches(page):
                raise Unrecognized(INTERRUPTED)
            for i in range(len(values)):
                if not page.fields[i].focused:
                    self.tap(page.fields[i].point)
                    page = self.form(original, i)
                if not page.fields[i].focused:
                    raise Unrecognized("未能確認遊戲輸入焦點，已停止，沒有重送。")
                self.act(dict(op="text", text=values[i]))
                values[i] = ""
                page = self.form(original, i + 1)
            self.tap(page.target)
        finally:
            values.clear()

    def finish(self):
        self.report("checking")
        allowed = {"confirm", "complete", "home"}
        while True:
            page = self.stable(allowed, waiting=True)
            if page.kind == "home":
                return
            if page.kind == "confirm":
                # Only the specific device-change question, following submission
                # and explicit confirmation of the old-device impact in Console.
                self.tap(page.target)
                allowed = {"complete", "home", "bonus"}
            elif page.kind == "complete":
                self.tap(page.target)
                allowed = {"title", "bonus", "home"}
            elif page.kind == "title":
                self.tap(page.start)
                allowed = {"bonus", "home"}
            elif page.kind == "bonus":
                self.tap(page.target)
                allowed = {"home"}
            self.report("checking")

    def open_form(self):
        """Safe stopping point for the local installer check. No game credentials."""
        self.report("title")
        page = self.stable({"title", "home", "form"}, waiting=True)
        if page.kind == "title":
            self.tap(page.target)
            self.report("form")
            page = self.stable({"form"}, waiting=True)
        return page

    def run(self):
        try:
            page = self.open_form()
            if page.kind == "home":
                return  # CloudVisit still verifies the name twice before binding.
            self.fill(page)
            self.finish()
        except Unrecognized:
            raise
        except Exception:
            # Provider responses, OCR exceptions and decoded values are private.
            raise Unrecognized(INTERRUPTED) from None
