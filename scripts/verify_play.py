"""Interactive, local-only Play check. Use the Worker image with a private TTY.

Only an explicitly named, stopped Drapo handset can be started. No game
credentials, image files, database, Secret Manager, CI or new device requests.
"""

import getpass
import os
from pathlib import Path
import re
import select
import signal
import sys
from threading import Event
import time
from types import SimpleNamespace
import warnings


def notice(step):
    # Fixed codes only. Optional local progress file for the caller monitoring
    # the isolated container. Neither transport errors nor screen text belong here.
    if not re.fullmatch("[a-z_]{1,32}", step):
        raise ValueError
    if Path("/run/play-check").is_dir():
        try:
            with open("/run/play-check/status", "a", encoding="ascii") as f:
                print(step, file=f)
        except OSError:
            pass


class Probe:
    def __init__(self, phone, stop, until, emit=notice):
        self.phone = phone
        self.stop = stop
        self.until = until
        self.emit = emit
        self.resume = Event()
        self.waiting = False
        self.router = SimpleNamespace(agent=None)
        self.delivery = SimpleNamespace(tenant=SimpleNamespace(device=phone.name), check=self.check)
        self.assisted = False

    def check(self):
        if self.stop.is_set() or time.monotonic() >= self.until:
            raise InterruptedError

    def pause(self, delay):
        self.stop.wait(delay)
        self.check()
        if self.waiting and select.select([sys.stdin], [], [], 0)[0]:
            if sys.stdin.readline().strip() == "GO":
                self.resume.set()

    def transfer_step(self, stage, message):
        self.emit(stage)
        print(message, flush=True)

    def store_step(self, stage):
        from portal.play_store import ATTENTION, STEPS

        self.emit(stage)
        print(STEPS[stage], flush=True)
        self.waiting = stage in ATTENTION
        if self.waiting:
            self.assisted = True
            print(
                "在指定的 Clousd 手機核對 Google 提示。完成後在此輸入 GO 再按 Enter。"
                "不要輸入驗證碼。Ctrl+C 會停止並嘗試關機。",
                flush=True,
            )

    def run(self, login):
        from portal.game_transfer import Transfer
        from portal.play_store import Installer

        setup = Installer(
            self.phone,
            pause=self.pause,
            check=self.check,
            report=self.store_step,
            resume=self.resume,
            credentials=lambda: login,
        )
        try:
            setup.run(self.until)
        finally:
            if "submit_password" in setup.done:
                self.emit("login_attempted")
            if "install" in setup.done:
                self.emit("install_attempted")
        if "submit_password" in setup.done:
            self.emit("login_assisted" if self.assisted else "login_submitted")
        else:
            self.emit("login_not_tested")
        self.emit("installation_tapped" if "install" in setup.done else "installation_not_tested")
        result = Transfer(self, self.until).open_form()
        if result.kind == "home":
            self.emit("already_home")
            print("這部手機已到角色首頁，不會轉移或更改角色。")
        elif result.target and len(result.fields) == 2 and not any(f.filled for f in result.fields):
            self.emit("blank_form")
            print("已核對空白引繼 Key 和 Password 兩欄。沒有輸入遊戲資料。")
        else:
            self.emit("form_unconfirmed")
            print("引繼欄或送出按鈕不完整，沒有輸入遊戲資料。")
        if "submit_password" not in setup.done:
            print("今次未經 Google 密碼登入，不能確認新帳密。")
        if "install" not in setup.done:
            print("今次未執行自動安裝，已確認遊戲套件及前景。")


def connect(label, key):
    from drapo.device import Clousd
    from portal.provision import SetupError, unique_device
    from scripts.play_session import verify_phone

    if not re.fullmatch("Drapo JP [a-f0-9]{16}", label):
        raise ValueError
    if not key or not key.isascii() or not key.isprintable() or any(ch.isspace() for ch in key):
        raise ValueError
    account = Clousd(key)
    try:
        item = unique_device(account.devices(), label)
    except SetupError:
        raise ValueError from None
    if not item or item.get("state") != "stopped":
        raise ValueError
    phone = Clousd(key, item["name"])
    if not verify_phone(phone, phone.name, label):
        raise ValueError
    return phone


def run():
    os.umask(0o077)
    if len(sys.argv) != 2 or not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("需要獨立互動終端機和一個預留標籤。")
    if os.environ.get("CLOUD_RUN_EXECUTION") or os.environ.get("K_SERVICE"):
        raise SystemExit("此檢查只可在本機執行。")
    label = sys.argv[1]
    if not re.fullmatch("Drapo JP [a-f0-9]{16}", label):
        raise SystemExit("請核對預留標籤。")
    import django

    os.environ.update(
        DJANGO_SETTINGS_MODULE="portal.settings",
        DRAPO_COMPONENT="worker",
        DRAPO_ORIGIN="https://local.invalid",
        DRAPO_WEB_STATE="/tmp/play-check",
        DATABASE_URL="postgresql://disabled:disabled@offline.invalid/local",
    )
    django.setup()
    from portal.play_account import _parse
    from portal.provision import unique_device
    from scripts.play_session import verify_phone

    warnings.simplefilter("error", getpass.GetPassWarning)
    print("Drapo 本機檢查 · 只用", label)
    print("請先在 Drapo 確認此手機已預留給你、沒有其他工作或操作員。")
    print("帳密不寫檔。Clousd 會處理 Google 登入，帳號可能保留在雲手機。")
    print("請用遊戲專用 Google 帳號。不要輸入遊戲 Key 或 Password。")
    notice("awaiting_clousd")
    try:
        phone = connect(label, getpass.getpass("Clousd API key（隱藏輸入）：").strip())
    except ValueError:
        notice("target_unconfirmed")
        raise SystemExit("無法核對標籤、專屬手機或關機狀態。沒有開機。") from None
    except Exception:
        notice("connection_failed")
        raise SystemExit("Clousd 連線或授權未通過。請核對 API key、裝置清單和權限。沒有開機。") from None
    print("已找到唯一一部指定且已關機的手機。")
    notice("awaiting_play")
    email = getpass.getpass("Google Play 電郵（隱藏輸入）：").strip()
    secret = getpass.getpass("Google Play 密碼（隱藏輸入）：")
    if secret != getpass.getpass("再次輸入 Google Play 密碼（隱藏輸入）："):
        notice("password_mismatch")
        raise SystemExit("兩次密碼不同，沒有開機。")
    try:
        login = _parse(dict(email=email, password=secret, standardTerms=False))
    except Exception:
        notice("invalid_profile")
        raise SystemExit("電郵或密碼格式無效，沒有開機。") from None
    del email, secret
    notice("awaiting_start")
    print("下一步會按量開機及下載遊戲，Clousd 會收租金及流量費。")
    print("最多等候 10 分鐘，關機核對另需時間。只到引繼入口，不會輸入遊戲資料。")
    if input("確認要測試請輸入 START 再按 Enter，其他輸入取消：") != "START":
        notice("cancelled")
        return
    item = unique_device(phone.devices(), label, phone.name)
    if not item or item.get("state") != "stopped":
        raise ValueError
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())
    until = time.monotonic() + 600
    notice("starting")
    try:
        with phone.lease(True):
            try:
                item = unique_device(phone.devices(), label, phone.name)
                if not item or item.get("state") != "running" or verify_phone(phone, phone.name, label):
                    raise ValueError
                probe = Probe(phone, stop, until)
                probe.pause(6)
                probe.run(login)
            except Exception:
                if stop.is_set():
                    notice("cancelled")
                elif time.monotonic() >= until:
                    notice("timed_out")
                raise
            finally:
                notice("closing")
    finally:
        try:
            stopped = verify_phone(phone, phone.name, label) and phone.state() == "stopped"
        except Exception:
            stopped = False
        if stopped:
            notice("stopped")
            print("已確認指定手機關機。")
        else:
            notice("check_power")
            print("未能確認關機，請立即在 Clousd 控制台核對。")


if __name__ == "__main__":
    try:
        run()
    except (Exception, KeyboardInterrupt):
        notice("failed")
        raise SystemExit("檢查已停止，沒有自動重送。請核對最後一步及手機狀態。") from None
