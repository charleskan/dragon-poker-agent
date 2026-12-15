"""A bounded Play Store setup on a fresh Drapo handset.

Only fixed UI operations are possible. Never return node text, observations,
credentials, provider errors or login screens to job status or to a model.
"""

from dataclasses import dataclass, replace
import re
import time
import unicodedata

from django.views.decorators.debug import sensitive_variables

from drapo.device import PACKAGE
from drapo.registration import Unrecognized
from scripts.play_session import PLAY
from . import play_account

GMS = "com.google.android.gms"
DETAIL = {
    "op": "intent",
    "intent": {
        "action": "android.intent.action.VIEW",
        "package": PLAY,
        "data": "market://details?id=" + PACKAGE,
    },
}

STEPS = {
    "checking": "正在核對日版遊戲的安裝狀態。",
    "store": "正在開啟 Google Play 的日版遊戲頁面。",
    "login": "正在登入 Google Play。",
    "install": "正在從 Google Play 安裝 Dragon Poker。",
    "open": "正在啟動 Dragon Poker 並核對前景程式。",
    "opened": "已確認 Dragon Poker 在前景。",
    "verify": "Google 要求額外驗證，等候管理員處理。",
    "consent": "Google 要求確認設定，等候管理員處理。",
    "manual": "未能確認安裝或啟動狀態，等候管理員核對。",
    "account": "登入資料需要管理員核對，沒有重送密碼。",
}
ATTENTION = frozenset(("verify", "consent", "manual", "account"))
VERIFY = (
    "2-step verification",
    "two-step verification",
    "verify it’s you",
    "verify it's you",
    "verify your identity",
    "verify your phone",
    "check your phone",
    "verification code",
    "enter the code",
    "one-time code",
    "enter your pin",
    "authenticator code",
    "recovery email",
    "backup code",
    "use your passkey",
    "captcha",
    "not a robot",
    "confirm it's you",
    "security key",
    "2 段階認証",
    "2段階認証",
    "本人確認",
    "確認コード",
    "暗証番号",
    "コードを入力",
    "再設定用のメール",
    "スマートフォンを確認",
    "ロボットではありません",
    "パスキーを使用",
    "兩步驟驗證",
    "兩步驗證",
    "兩步驟認證",
    "確認你的身分",
    "驗證碼",
    "一次性密碼",
    "備用碼",
    "檢查你的手機",
    "不是機器人",
    "两步验证",
    "验证码",
    "一次性密码",
    "验证您的身份",
)
BAD_LOGIN = (
    "wrong password",
    "incorrect password",
    "couldn’t sign you in",
    "couldn't sign you in",
    "couldn’t find your google account",
    "couldn't find your google account",
    "パスワードが正しくありません",
    "パスワードが違います",
    "ログインできませんでした",
    "密碼錯誤",
    "密碼不正確",
    "密码错误",
)
REVIEW = (
    "payment method",
    "add a payment",
    "confirm purchase",
    "subscription offer",
    "buy now",
    "google services",
    "back up to google",
    "turn on backup",
    "device management",
    "parental consent",
    "change password",
    "create a password",
    "new password",
    "confirm your password",
    "add a phone number",
    "新しいパスワード",
    "パスワードの変更",
    "パスワードを作成",
    "電話番号を追加",
    "變更密碼",
    "新密碼",
    "建立密碼",
    "新密码",
    "更改密码",
    "お支払い方法",
    "購入の確認",
    "バックアップを有効",
    "google サービス",
    "保護者の同意",
    "付款方式",
    "支付方式",
    "確認購買",
    "開啟備份",
    "启用备份",
    "google 服務",
    "google 服务",
)
LOGIN = ("sign in", "ログイン", "登入", "登录")
NEXT = ("next", "次へ", "下一步")
EMAIL = (
    "email or phone",
    "email or phone number",
    "メールアドレスまたは電話番号",
    "メールアドレスまたは電話",
    "電子郵件地址或電話號碼",
    "電子郵件地址或電話",
    "电子邮件地址或电话号码",
    "邮箱或电话号码",
)
PASSWORD = (
    "enter your password",
    "password",
    "パスワードを入力",
    "パスワード",
    "輸入密碼",
    "密碼",
    "输入密码",
    "密码",
)
TERMS = ("terms of service", "terms of use", "利用規約", "服務條款", "服务条款")
AGREE = ("i agree", "同意する", "我同意", "同意")
INSTALL = ("install", "インストール", "安裝", "安装")
TITLE = ("ドラゴンポーカー", "dragon poker")
PUBLISHER = ("asobism", "asobism co.,ltd.", "asobism co., ltd.", "アソビズム")
AUTH_ACTIVITY = re.compile(
    r"^(?:com\.google\.android\.gms/)?(?:com\.google\.android\.gms)?\.?auth\."
    r"(?:uiflows|login|setup)\.[A-Za-z0-9_.$]+$"
)


def normal(text):
    if not isinstance(text, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass(frozen=True, repr=False)
class Node:
    box: tuple
    labels: tuple
    kind: str
    enabled: bool
    click: bool
    focused: bool
    password: bool
    identifier: str

    @property
    def center(self):
        a, b, c, d = self.box
        return (a + c) // 2, (b + d) // 2

    def has(self, words):
        return any(s in words for s in self.labels)


def observation_reason(data):
    """Keep only fixed categories for boot recovery and local diagnostics."""
    if not isinstance(data, dict):
        return "invalid_response"
    package = data.get("package")
    if package in ("com.android.launcher3", "com.google.android.apps.nexuslauncher"):
        return "launcher"
    if package in (
        "com.android.systemui",
        "com.android.permissioncontroller",
        "com.google.android.permissioncontroller",
        "com.google.android.setupwizard",
    ):
        return "system_page"
    if not package:
        return "no_foreground"
    if package not in (PLAY, GMS):
        return "other_app"
    if data.get("ui_error") or not isinstance(data.get("ui"), list):
        return "ui_unavailable"
    if any(
        isinstance(n, dict)
        and n.get("pkg") != package
        and (n.get("focused") or n.get("class") == "android.widget.EditText")
        for n in data["ui"]
    ):
        return "overlay"
    return "invalid_store_tree"


@dataclass(frozen=True, repr=False)
class Screen:
    package: str
    activity: str
    seq: int
    height: int
    nodes: tuple

    @classmethod
    def parse(cls, data):
        # Clousd always attaches an image to /observe. Do not decode or store it.
        if not isinstance(data, dict):
            return None
        data.pop("image", None)
        package = data.get("package")
        activity = data.get("activity", "")
        size = data.get("screen")
        if not isinstance(size, dict):
            return None
        w, h = size.get("w"), size.get("h")
        seq, ui = data.get("seq"), data.get("ui")
        if (
            package not in (PLAY, GMS)
            or not isinstance(activity, str)
            or type(seq) is not int
            or seq < 0
            or not isinstance(ui, list)
            or len(ui) > 500
            or data.get("ui_error")
            or type(w) is not int
            or type(h) is not int
            or not 0 < w < h <= 8192
        ):
            return None
        nodes = []
        for raw in ui:
            if not isinstance(raw, dict):
                return None
            if raw.get("pkg") != package:
                if raw.get("focused") or raw.get("class") == "android.widget.EditText":
                    return None
                continue
            box = raw.get("b")
            if (
                not isinstance(box, list)
                or len(box) != 4
                or any(type(n) is not int for n in box)
                or not 0 <= box[0] < box[2] <= w
                or not 0 <= box[1] < box[3] <= h
            ):
                continue
            if not isinstance(raw.get("class", ""), str):
                return None
            private = raw.get("password") is True
            labels = tuple(s for s in (normal(raw.get("text")), normal(raw.get("desc"))) if s)
            if private:
                # Never retain or compare a typed password. Only a literal field
                # prompt, or the fact that the field is populated, is relevant.
                labels = tuple(s if s in PASSWORD else "•" for s in labels)
            nodes.append(
                Node(
                    tuple(box),
                    labels,
                    raw.get("class", ""),
                    not raw.get("disabled"),
                    raw.get("click") is True,
                    raw.get("focused") is True,
                    private,
                    normal(raw.get("id")),
                )
            )
        return cls(package, activity, seq, h, tuple(nodes))

    def has(self, words):
        return any(node.has(words) for node in self.nodes)

    def contains(self, words):
        return any(term in s for n in self.nodes for s in n.labels for term in words)

    def only_account(self, email):
        # A chooser or multiple identities cannot prove the selected account.
        shown = {s for n in self.nodes for s in n.labels if "@" in s}
        return shown == {normal(email)}

    def button(self, words):
        """Resolve a unique actionable label, including a label inside a button."""
        matches = set()
        for n in self.nodes:
            if not n.enabled or not n.has(words):
                continue
            x, y = n.center
            if any(
                not parent.enabled
                and parent.box[0] <= x < parent.box[2]
                and parent.box[1] <= y < parent.box[3]
                for parent in self.nodes
            ):
                continue
            if n.click or n.kind == "android.widget.Button":
                matches.add(n.center)
                continue
            for parent in self.nodes:
                a, b, c, d = parent.box
                if (
                    parent.enabled
                    and parent.click
                    and a <= x < c
                    and b <= y < d
                    and d - b < self.height * 0.13
                ):
                    matches.add(n.center)
        return next(iter(matches)) if len(matches) == 1 else None

    def sign_in_button(self):
        """Official Play sometimes draws its logo without any accessible text."""
        if self.package != PLAY or any(n.kind == "android.widget.EditText" for n in self.nodes):
            return None
        point = self.button(LOGIN)
        if not point:
            return None
        if self.contains(("google play", "play ストア", "play 商店")):
            return point
        # The unbranded welcome layout has a short explanatory line immediately
        # above one enabled native Sign in button. Never infer a tap from a
        # remembered position or a generic sign-in label in another app.
        x, y = point
        buttons = [
            n
            for n in self.nodes
            if n.enabled and n.click and n.kind == "android.widget.Button" and n.has(LOGIN)
        ]
        if (
            len(buttons) != 1
            or buttons[0].center != point
            or not 0.4 * self.height < y < 0.87 * self.height
        ):
            return None
        actions = set(buttons[0].labels).intersection(LOGIN)
        if any(
            n.enabled
            and not n.click
            and n.kind == "android.widget.TextView"
            and n.box[0] < x < n.box[2]
            and 0 <= buttons[0].box[1] - n.box[3] <= 0.15 * self.height
            and any(token in text and token != text for token in actions for text in n.labels)
            for n in self.nodes
        ):
            return point
        return None

    def install_button(self):
        # The app header and its free button must form one compact group at
        # the top of the details page. Ignore recommendations further down.
        point = self.button(INSTALL)
        if not point or point[1] > 0.50 * self.height:
            return None
        names = {n.center[1] for n in self.nodes if n.has(TITLE) and n.enabled}
        authors = {n.center[1] for n in self.nodes if n.has(PUBLISHER) and n.enabled}
        if len(names) != 1 or len(authors) != 1:
            return None
        title, author = names.pop(), authors.pop()
        if (
            title <= 0.31 * self.height
            and 0 < author - title <= 0.12 * self.height
            and 0 < point[1] - author <= 0.19 * self.height
        ):
            return point
        return None


@dataclass(frozen=True)
class Step:
    name: str
    point: tuple | None = None


WAIT = Step("wait")


def tap(screen, name, words):
    point = screen.button(words)
    return Step(name, point) if point else WAIT


def decide(screen, done, login=None):
    """Classify a single UI tree. The result cannot contain a credential or page text."""
    if not screen:
        return WAIT
    if screen.contains(VERIFY):
        return Step("verify")
    if screen.contains(BAD_LOGIN):
        return Step("account")
    if screen.contains(REVIEW):
        return Step("consent")
    if screen.package == PLAY:
        if screen.contains(("google play を更新しています", "updating google play")) and screen.contains(
            ("しばらくしてから再試行します", "try again later")
        ):
            return tap(screen, "language", ("ok", "確定"))
        if screen.has(TITLE):
            point = screen.install_button()
            return Step("install", point) if point else WAIT
        point = screen.sign_in_button()
        return Step("sign_in", point) if point else WAIT
    if screen.package != GMS or not AUTH_ACTIVITY.fullmatch(screen.activity):
        return WAIT
    edits = [n for n in screen.nodes if n.enabled and n.kind == "android.widget.EditText"]
    if not edits and screen.contains(TERMS) and screen.contains(("google play",)):
        if any(
            n.enabled and n.kind.endswith(("Switch", "RadioButton", "CheckBox", "ToggleButton"))
            for n in screen.nodes
        ):
            return Step("consent")
        if not login:
            return Step("load")
        if not login.standard_terms or not screen.only_account(login.email):
            return Step("consent")
        return tap(screen, "agree", AGREE)
    if len(edits) != 1:
        return WAIT
    field = edits[0]
    identifier = field.identifier.rsplit("/", 1)[-1]
    if re.search(r"pin|otp|verification|captcha|challenge|recovery|code", identifier):
        return Step("verify")
    if field.password:
        if not (identifier in ("password", "passwd", "passwordinput") or screen.has(PASSWORD)):
            return WAIT
        tag, hints = "password", PASSWORD
    elif (screen.has(EMAIL) or field.identifier.endswith("identifierid")) and screen.has(LOGIN):
        tag, hints = "email", EMAIL
    elif "email" in done and login and normal(login.email) in field.labels and screen.has(LOGIN):
        tag, hints = "email", EMAIL
    else:
        return WAIT
    if not login:
        return Step("load")
    address = normal(login.email)
    if field.password:
        if not screen.only_account(address):
            return Step("account")
        if "password" in done:
            return tap(screen, "submit_password", NEXT) if "•" in field.labels else WAIT
        if "•" in field.labels:
            return Step("account")
    else:
        if address in field.labels:
            return tap(screen, "submit_email", NEXT)
        if "email" in done:
            return WAIT
        if any(text not in hints for text in field.labels):
            return Step("account")
    if not field.focused:
        return Step("focus_" + tag, field.center)
    return Step(tag)


class Installer:
    """Single-job driver. No repeated submissions on ambiguity or auth failure."""

    def __init__(
        self, phone, *, pause, check, report, resume, credentials, now=time.monotonic, authorize=None
    ):
        self.phone = phone
        self.pause = pause
        self.check = check
        self.report = report
        self.resume = resume
        self.credentials = credentials
        self.authorize = authorize
        self.now = now
        self.done = set()
        self.step = None
        self.login = None
        self.observation = ""

    def status(self, step):
        if step != self.step:
            self.step = step
            self.report(step)

    def guard(self):
        self.check()
        if self.now() >= self.until:
            raise Unrecognized("等候安裝或引繼已滿 10 分鐘。可重用同一部手機。")

    def action(self, payload):
        self.guard()
        return self.phone.call("POST", self.phone.path + "/action", payload)

    def installed(self):
        packages = self.action({"op": "installed"}).get("packages")
        if not isinstance(packages, list):
            raise Unrecognized("無法核對已安裝的套件，已停止設定。")
        return PACKAGE in packages

    def front(self, package):
        data = self.action({"op": "app_info", "package": package}).get("data")
        return isinstance(data, dict) and data.get("foreground") is True

    def store(self):
        self.status("store")
        self.action(DETAIL)
        self.pause(1.4)

    def observe(self):
        self.guard()
        raw = self.phone.call("GET", self.phone.path + "/observe?w=160&ui=1")
        screen = Screen.parse(raw)
        self.observation = "ready" if screen else observation_reason(raw)
        return screen

    @sensitive_variables()
    def dispatch(self, screen, step):
        # No value is interpolated into a URL, a shell command or an event.
        if self.authorize:
            self.authorize()
        self.guard()
        self.done.add(step.name)
        if step.name in ("email", "password"):
            value = self.login.email if step.name == "email" else self.login.password
            if not value:
                raise Unrecognized("無法核對登入欄位，已停止操作。")
            command = dict(op="text", text=value)
            if step.name == "password":
                self.login = replace(self.login, password="")
        else:
            x, y = step.point
            command = dict(op="tap", x=x, y=y)
        response = self.phone.call(
            "POST", self.phone.path + "/act", dict(command, seq=screen.seq, settle=True)
        )
        if response.get("ok") is not True:
            raise Unrecognized("商店操作沒有收到確認，已停止，沒有重送。")

    def assistance(self, reason, *, from_gms=False):
        # The administrator owns all input until explicit resumption, or until
        # verification returns to the Play Store by itself. Never read an OTP.
        if self.login and self.login.password:
            self.login = None
        self.resume.clear()
        self.status(reason)
        while True:
            self.guard()
            if self.resume.is_set():
                self.resume.clear()
                return
            self.pause(2)
            if reason == "verify" and from_gms and not self.resume.is_set() and self.front(PLAY):
                return

    def open_game(self):
        """After installation, only check foreground. Never type or reopen Play."""
        self.login = None
        self.status("open")
        # A verification callback may have just checked the foreground and
        # package list. Repay a request interval before another /action.
        self.pause(0.65)
        already_open = self.front(PACKAGE)
        self.pause(1.25)
        if not already_open:
            self.guard()
            self.phone.act({"op": "open_app", "package": PACKAGE})
        end = self.now() + 24
        while True:
            self.pause(1.8)
            if self.front(PACKAGE):
                self.pause(1.5)
                if self.front(PACKAGE):
                    self.status("opened")
                    return
            if self.now() >= end:
                if self.step != "manual":
                    self.resume.clear()
                    self.status("manual")
                if self.resume.is_set():
                    self.resume.clear()
                    self.status("open")
                    end = self.now() + 24

    def wait_for_install(self):
        """Allow slow downloads. After a tap, never send another store action."""
        self.login = None
        deadline = self.now() + 105
        inspect_at = self.now() + 12
        while True:
            if self.installed():
                return self.open_game()
            if self.now() >= deadline:
                if self.step != "manual":
                    self.resume.clear()
                    self.status("manual")
                if self.resume.is_set():
                    self.resume.clear()
                    self.status("install")
                    deadline = self.now() + 105
                    inspect_at = self.now() + 12
            elif self.now() >= inspect_at:
                # Only look for a store prompt. Do not inspect screens while
                # the admin is in control, or after the app starts.
                screen = self.observe()
                step = decide(screen, self.done)
                if step.name in ATTENTION:
                    from_gms = screen.package == GMS
                    del screen
                    self.assistance(step.name, from_gms=from_gms)
                    self.status("install")
                    deadline = self.now() + 105
                inspect_at = self.now() + 15
            self.pause(4)

    def run(self, until):
        self.until = until
        try:
            self._run()
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as error:
            if isinstance(error, Unrecognized):
                raise
            # Never expose provider HTTP bodies or credentials to Django or logs.
            raise Unrecognized("商店連線未能核對，已停止操作。請重試同一部手機。") from None
        finally:
            self.login = None

    def _run(self):
        self.status("checking")
        if self.installed():
            return self.open_game()
        self.store()
        last = None
        last_progress = self.now()
        check_install = self.now() + 8
        boot_reopens = 0
        booting = True
        while True:
            self.guard()
            if self.now() >= check_install:
                if self.installed():
                    return self.open_game()
                check_install = self.now() + 5
                self.pause(1.2)
            start = self.now()
            screen = self.observe()
            step = decide(screen, self.done, self.login)
            if booting:
                if screen is not None or self.observation not in (
                    "launcher",
                    "no_foreground",
                    "ui_unavailable",
                ):
                    booting = False
                    last_progress = self.now()
                elif self.now() - last_progress >= 10 and boot_reopens < 2:
                    # Some Android boots return to the launcher after accepting
                    # our first market intent. A repeated observation must
                    # confirm the launcher before reopening this exact listing.
                    if self.observation == "launcher":
                        self.pause(1.1)
                        if self.observe() is None and self.observation == "launcher":
                            self.pause(0.7)
                            self.store()
                    boot_reopens += 1
                    last = None
                    last_progress = self.now()
                    continue
            if step.name == "load":
                try:
                    self.login = self.credentials()
                except play_account.ProfileUnavailable:
                    raise Unrecognized("未能讀取專用 Google Play 帳號，請管理員核對設定。") from None
                last = None
                self.pause(0.8)
                continue
            if step.name in ATTENTION:
                from_gms = screen.package == GMS
                del screen
                self.assistance(step.name, from_gms=from_gms)
                self.status("checking")
                last = None
                check_install = 0
                last_progress = self.now()
                continue
            if step.name == "wait" or step.name in self.done or self.now() - last_progress >= 25:
                last = None
                elapsed = self.now() - last_progress
                if (
                    screen
                    and screen.package == PLAY
                    and "return" not in self.done
                    and not screen.has(LOGIN)
                    and elapsed >= 6
                    and step.name == "wait"
                    and not screen.has(TITLE)
                ):
                    # Google often loses the deep link after sign-in.
                    self.done.add("return")
                    self.store()
                    last_progress = self.now()
                elif elapsed >= 25:
                    del screen
                    self.assistance("manual")
                    self.status("checking")
                    last_progress = self.now()
                    check_install = 0
                else:
                    self.pause(1.1)
                continue
            fields = tuple(
                (n.box, n.identifier, n.focused, n.password)
                for n in screen.nodes
                if n.kind == "android.widget.EditText"
            )
            marker = (screen.package, screen.activity, screen.height, fields, step)
            observed = self.now()
            if observed - start > 4:
                last = None
                self.pause(0.85)
                continue
            if not last or marker != last[0] or screen.seq <= last[1] or observed - last[2] > 5:
                last = (marker, screen.seq, observed)
                self.pause(0.85)
                continue
            # Use the newer observation's sequence. Never resend a text command.
            self.status("install" if step.name == "install" else "login")
            self.dispatch(screen, step)
            del screen
            last = None
            self.pause(1.3)
            last_progress = self.now()
            if step.name == "install":
                return self.wait_for_install()
