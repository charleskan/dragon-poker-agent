"""Synthetic Android UI trees. No Google, Clousd, user Keychain or network access."""

from copy import deepcopy
from dataclasses import replace
import json
from threading import Event
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from drapo.device import Clousd, PACKAGE
from drapo.registration import Unrecognized
from scripts.play_session import PLAY
from . import play_account
from .play_account import Login
from .play_store import DETAIL, GMS, Installer, Screen, Step, decide, WAIT
from .tests import fixtures, send

SAMPLE = Login("player@example.invalid", "Example only & 47?= /not-real")
AUTH = "com.google.android.gms/.auth.uiflows.minutemaid.MinuteMaidActivity"


def node(text, *, kind="android.widget.TextView", y=150, **more):
    return dict({"text": text, "b": [55, y, 495, y + 72], "class": kind}, **more)


def field(text, *, secret=False, focused=True, **more):
    return node(text, kind="android.widget.EditText", password=secret, focused=focused, y=560, **more)


def button(text, y=750):
    return node(text, kind="android.widget.Button", click=True, y=y)


def page(*items, pkg=GMS, activity=AUTH, seq=1):
    return dict(
        package=pkg,
        activity=activity,
        seq=seq,
        screen=dict(w=720, h=1600),
        image={"data": "MUST NOT BE DECODED"},
        ui=[dict({"pkg": pkg}, **item) for item in items],
    )


def listing(publisher="asobism", title="ドラゴンポーカー", cta="インストール"):
    return page(
        node(title),
        node(publisher, y=228),
        button(cta, y=365),
        node("アプリ内購入あり", y=285),
        pkg=PLAY,
        activity=".AssetBrowserActivity",
    )


def email_page(value="", focused=True):
    return page(
        node("ログイン"),
        field(value or "メールアドレスまたは電話番号", focused=focused, id="identifierId"),
        button("次へ"),
    )


def password_page(value="", email=SAMPLE.email, focused=True):
    return page(node(email), field(value, secret=True, focused=focused, id="Passwd"), button("次へ"))


class Store:
    """A closed Android simulator. Only the expected action advances a screen."""

    def __init__(self, *, challenge=False, terms=False, installed=False):
        self.current = "ready" if installed else "start"
        self.challenge = challenge
        self.terms = terms
        self.seq = 0
        self.clock = 0.0
        self.calls = []
        self.observed = []
        self.steps = []
        self.resume = Event()
        self.pause_hook = None
        self.act_hook = None
        self.transport_failure = None
        self.path = "/devices/new-id"
        self.name = "new-id"

    def pause(self, seconds):
        self.clock += seconds
        if self.pause_hook:
            self.pause_hook(self)

    def driver(self, secret=SAMPLE, check=lambda: None):
        return Installer(
            self,
            pause=self.pause,
            check=check,
            report=self.steps.append,
            resume=self.resume,
            credentials=lambda: secret,
            now=lambda: self.clock,
        )

    def tree(self):
        return {
            "start": page(node("Google Play"), button("ログイン"), pkg=PLAY),
            "email": email_page(focused=False),
            "writing": email_page(),
            "entered": email_page(SAMPLE.email),
            "password": password_page(),
            "hidden": password_page("••••••••"),
            "challenge": page(node("2-Step Verification"), field("Verification code"), button("Next")),
            "terms": page(node(SAMPLE.email), node("Google Play 利用規約", y=250), button("同意する")),
            "listing": listing(),
            "other": page(node("no"), pkg="unrelated.app"),
            "failed": page(node("Wrong password"), field("Password", secret=True), button("Next")),
        }[self.current]

    def call(self, method, path, payload=None):
        self.calls.append((method, path, deepcopy(payload)))
        if method == "GET" and path == self.path + "/observe?w=160&ui=1":
            self.seq += 1
            self.observed.append(self.current)
            return dict(self.tree(), seq=self.seq)
        if method == "POST" and path == self.path + "/action":
            if payload == {"op": "installed"}:
                return {"packages": [PLAY, PACKAGE] if self.current in ("ready", "game") else [PLAY]}
            if payload == DETAIL:
                return {"ok": True}
            if payload == {"op": "open_app", "package": PACKAGE} and self.current == "ready":
                self.current = "game"
                return {"ok": True}
            if payload["op"] == "app_info":
                return {
                    "data": {
                        "foreground": (payload["package"] == PACKAGE and self.current == "game")
                        or (payload["package"] == PLAY and self.current == "listing")
                    }
                }
        if method == "POST" and path == self.path + "/act":
            if payload.get("seq") != self.seq or payload.get("settle") is not True:
                raise AssertionError("Input did not use the current sequence")
            if self.act_hook:
                self.act_hook(self, payload)
            if payload["op"] == "text":
                if self.current == "writing" and payload["text"] == SAMPLE.email:
                    self.current = "entered"
                elif self.current == "password" and payload["text"] == SAMPLE.password:
                    self.current = "hidden"
                else:
                    raise AssertionError("Unexpected field or duplicate submission")
            elif payload["op"] == "tap":
                previous = self.current
                self.current = {
                    "start": "email",
                    "email": "writing",
                    "entered": "password",
                    "hidden": "challenge" if self.challenge else "terms" if self.terms else "listing",
                    "terms": "listing",
                    "listing": "ready",
                }[previous]
                if (payload["x"], payload["y"]) != (
                    275,
                    {"email": 596, "listing": 401}.get(previous, 786),
                ):
                    raise AssertionError("Wrong UI node")
            else:
                raise AssertionError("Unsupported command")
            return {"ok": True, "seq": self.seq}
        raise AssertionError((method, path))

    def act(self, payload):
        return self.call("POST", self.path + "/action", payload)

    @property
    def typed(self):
        return [data["text"] for _, _, data in self.calls if data and data["op"] == "text"]


class DecisionTests(SimpleTestCase):
    def decision(self, data, done=(), login=SAMPLE):
        return decide(Screen.parse(deepcopy(data)), set(done), login)

    def test_google_fields_require_auth_origin_and_address(self):
        self.assertEqual(self.decision(email_page()), Step("email"))
        self.assertEqual(self.decision(password_page()), Step("password"))
        self.assertEqual(self.decision(password_page(email="other@example.invalid")), Step("account"))
        self.assertEqual(self.decision(password_page("•••")), Step("account"))
        self.assertEqual(self.decision(password_page(), ("password",)), WAIT)
        self.assertEqual(self.decision(password_page("•••"), ("password",)).name, "submit_password")
        self.assertEqual(self.decision(email_page("wrong@example.invalid")), Step("account"))
        self.assertEqual(self.decision(password_page(focused=False)).name, "focus_password")
        for change in (
            {"package": "lookalike.gms"},
            {"activity": "com.evil/.auth.login.Activity"},
            {"activity": "com.google.android.gms/.payments.AuthActivity"},
            {"seq": False},
            {"ui_error": "not_ready"},
            {"screen": {"w": 1, "h": 1}},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.decision({**password_page(), **change}), WAIT)
        for change in (
            {"pkg": "other"},
            {"disabled": True},
            {"b": [-3, 0, 300, 450]},
            {"password": False},
            {"class": "android.widget.TextView"},
        ):
            data = password_page()
            data["ui"][1].update(change)
            self.assertEqual(self.decision(data), WAIT)
        two = password_page()
        two["ui"].append(two["ui"][1])
        self.assertEqual(self.decision(two), WAIT)

    def test_play_welcome_with_a_graphic_logo(self):
        # Bounds match the observed 1080 x 2400 Play welcome layout. These
        # localized labels are synthetic. No screen content is in the fixture.
        for action, caption in (
            ("Sign in", "Sign in to see your apps"),
            ("ログイン", "ログインしてアプリを入手"),
            ("登入", "登入以取得應用程式"),
            ("登录", "请登录以使用应用"),
        ):
            data = page(
                node("", kind="android.widget.ImageView", click=True, b=[972, 120, 1056, 204]),
                node(caption, b=[108, 1340, 972, 1438]),
                node(action, kind="android.widget.Button", click=True, b=[382, 1538, 697, 1633]),
                pkg=PLAY,
                activity=".WelcomeActivity",
            )
            data["screen"] = dict(w=1080, h=2400)
            self.assertEqual(self.decision(data), Step("sign_in", (539, 1585)))
            for changed in (
                dict(data, package="untrusted"),
                dict(data, ui=data["ui"][2:]),
                dict(data, ui=data["ui"] + [dict(data["ui"][2], b=[382, 1680, 697, 1760])]),
                dict(data, ui=data["ui"] + [dict(field(""), pkg=PLAY)]),
                dict(data, ui=[dict(data["ui"][1], b=[108, 200, 972, 258]), data["ui"][2]]),
                dict(data, ui=[data["ui"][1], dict(data["ui"][2], disabled=True)]),
            ):
                self.assertEqual(self.decision(changed), WAIT)
            data["ui"].append(dict(node("2-Step Verification"), pkg=PLAY))
            self.assertEqual(self.decision(data), Step("verify"))

    def test_exact_listing_and_unambiguous_free_install(self):
        for text in ("Install", "インストール", "安裝", "安装"):
            self.assertEqual(self.decision(listing(cta=text)).name, "install")
        for data in (
            listing(title="ドラゴンポーカー 2"),
            listing(publisher="unknown"),
            listing(cta="¥300"),
            listing(cta="アプリ内購入"),
            listing(cta="Install on more devices"),
            listing(cta="Uninstall"),
        ):
            self.assertEqual(self.decision(data), WAIT)
        two = listing()
        two["ui"].append(dict(button("Install", y=600), pkg=PLAY))
        self.assertEqual(self.decision(two), WAIT)
        for offset in (20, 675, 1450):
            other = listing()
            other["ui"][2] = dict(button("Install", y=offset), pkg=PLAY)
            self.assertEqual(self.decision(other), WAIT)
        disabled = listing()
        disabled["ui"].append(dict(node("", y=365, disabled=True), pkg=PLAY))
        self.assertEqual(self.decision(disabled), WAIT)

    def test_masked_pin_or_ambiguous_account_is_not_a_password(self):
        for key in ("totpPin", "id/verificationCode", "recovery", "captcha", "pin"):
            data = password_page()
            data["ui"][1]["id"] = key
            self.assertEqual(self.decision(data), Step("verify"))
        data = password_page()
        data["ui"][1].pop("id")
        self.assertEqual(self.decision(data), WAIT)
        data["ui"].append(dict(node("パスワードを入力"), pkg=GMS))
        self.assertEqual(self.decision(data), Step("password"))
        data["ui"].append(dict(node("backup@example.invalid"), pkg=GMS))
        self.assertEqual(self.decision(data), Step("account"))

    def test_other_overlay_and_invalid_screen(self):
        for row in (
            dict(node("Overlay", focused=True), pkg="other"),
            dict(field(""), pkg="other"),
            None,
        ):
            data = password_page()
            data["ui"].append(row)
            self.assertEqual(self.decision(data), WAIT)
        for data in (None, ["no"], dict(password_page(), screen=42)):
            self.assertEqual(self.decision(data), WAIT)
        sensitive = password_page(SAMPLE.password)
        self.assertNotIn(SAMPLE.password, str(Screen.parse(sensitive).nodes[1].labels))
        self.assertNotIn("image", sensitive)

    def test_verification_consent_and_payment_pause_before_inputs(self):
        for text, key in (
            ("Verify it’s you", "verify"),
            ("確認コード", "verify"),
            ("CAPTCHA", "verify"),
            ("2 段階認証", "verify"),
            ("付款方式", "consent"),
            ("Google services", "consent"),
            ("Wrong password", "account"),
        ):
            data = password_page()
            data["ui"].append(dict(node(text), pkg=GMS))
            self.assertEqual(self.decision(data), Step(key))
        data = page(node(SAMPLE.email), node("Google Play Terms of Service"), button("I agree"))
        self.assertEqual(self.decision(data), Step("consent"))
        self.assertEqual(self.decision(data, login=replace(SAMPLE, standard_terms=True)).name, "agree")
        data["ui"].append(dict(node("Optional backup", kind="android.widget.Switch"), pkg=GMS))
        self.assertEqual(
            self.decision(data, login=replace(SAMPLE, standard_terms=True)), Step("consent")
        )

    def test_language_update_dialog_is_specific(self):
        ok = page(
            node("Google Play を更新しています"),
            node("しばらくしてから再試行します"),
            button("OK"),
            pkg=PLAY,
        )
        self.assertEqual(self.decision(ok).name, "language")
        self.assertEqual(self.decision(page(button("OK"), pkg=PLAY)), WAIT)


class InstallerTests(SimpleTestCase):
    def test_email_password_install_then_verify_foreground(self):
        store = Store()
        setup = store.driver()
        setup.run(600)
        self.assertEqual(store.current, "game")
        self.assertEqual(store.typed, [SAMPLE.email, SAMPLE.password])
        self.assertEqual(store.steps, ["checking", "store", "login", "install", "open", "opened"])
        self.assertIsNone(setup.login)
        self.assertNotIn("game", store.observed)
        self.assertEqual(sum(1 for _, _, p in store.calls if p and p["op"] == "open_app"), 1)
        self.assertTrue(all(store.observed.count(s) >= 2 for s in set(store.observed)))

    def test_preinstalled_does_not_open_keychain_or_observe(self):
        store = Store(installed=True)
        setup = store.driver()
        setup.credentials = Mock(side_effect=AssertionError("Read credentials unnecessarily"))
        setup.run(600)
        self.assertEqual(store.steps, ["checking", "open", "opened"])
        self.assertFalse(store.observed)
        setup.credentials.assert_not_called()

    def test_slow_download_never_reinstalls_or_reads_more_credentials(self):
        store = Store()
        store.current = "listing"
        started = []

        def slow(s):
            if s.current == "ready" and not started:
                started.append(s.clock)
                s.current = "listing"
            if started and s.clock >= started[0] + 140 and s.current == "listing":
                s.current = "ready"

        store.pause_hook = slow
        driver = store.driver()
        driver.credentials = Mock(side_effect=AssertionError("Unexpected login"))
        driver.run(600)
        self.assertIn("manual", store.steps)
        self.assertEqual(store.steps[-1], "opened")
        self.assertEqual(sum(1 for _, path, _ in store.calls if path.endswith("/act")), 1)
        self.assertLess(len(store.observed), 12)
        driver.credentials.assert_not_called()

    def test_preopened_and_game_redirect_are_not_relaunched(self):
        store = Store(installed=True)
        store.current = "game"
        store.driver().run(600)
        self.assertEqual(store.steps[-1], "opened")
        self.assertFalse(any(p.get("op") == "open_app" for _, _, p in store.calls if p))
        store = Store(installed=True)

        def bounce(s):
            if s.current == "game" and s.clock < 30:
                s.current = "ready"
            elif s.clock >= 30:
                s.current = "game"

        store.pause_hook = bounce
        store.driver().run(90)
        self.assertIn("manual", store.steps)
        self.assertEqual(store.steps[-1], "opened")
        self.assertEqual(sum(1 for _, _, p in store.calls if p and p["op"] == "open_app"), 1)
        self.assertFalse(store.observed)

    def test_verified_return_does_not_keep_password_in_driver(self):
        store = Store(challenge=True)
        driver = store.driver()

        def check(s):
            if s.steps[-1] == "verify":
                self.assertFalse(driver.login and driver.login.password)
                s.current = "listing"

        store.pause_hook = check
        driver.run(600)
        self.assertEqual(store.steps[-1], "opened")

    def test_two_step_verification_waits_without_reading_the_code(self):
        store = Store(challenge=True)

        def approve(s):
            if s.steps[-1] == "verify" and s.clock > 35:
                s.current = "listing"

        store.pause_hook = approve
        store.driver().run(600)
        self.assertIn("verify", store.steps)
        self.assertEqual(store.typed, [SAMPLE.email, SAMPLE.password])
        self.assertEqual(store.observed.count("challenge"), 1)
        self.assertEqual(store.steps[-1], "opened")

    def test_terms_optional_never_blindly_accepted(self):
        store = Store(terms=True)
        with self.assertRaises(Unrecognized):
            store.driver().run(50)
        self.assertEqual(store.current, "terms")
        self.assertEqual(store.steps[-1], "consent")
        self.assertEqual(store.observed.count("terms"), 1)
        store = Store(terms=True)
        store.driver(replace(SAMPLE, standard_terms=True)).run(600)
        self.assertEqual(store.steps[-1], "opened")

    def test_no_retry_or_credentials_in_errors(self):
        store = Store()
        attempts = []

        def lost(s, data):
            if s.current == "password":
                attempts.append(data["seq"])
                raise RuntimeError("provider error: " + SAMPLE.password)

        store.act_hook = lost
        driver = store.driver()
        with self.assertRaises(Unrecognized) as raised:
            driver.run(600)
        self.assertEqual(len(attempts), 1)
        self.assertIsNone(driver.login)
        self.assertNotIn(SAMPLE.email + SAMPLE.password, str(raised.exception))
        self.assertNotIn(SAMPLE.password, repr(driver) + str(raised.exception) + repr(SAMPLE))
        self.assertNotIn(SAMPLE.email, str(store.steps))

    def test_cancellation_on_second_observation_prevents_typing(self):
        store = Store()

        def stop():
            if store.observed.count("password") >= 2:
                raise Unrecognized("cancelled")

        with self.assertRaisesRegex(Unrecognized, "cancelled"):
            store.driver(check=stop).run(600)
        self.assertEqual(store.typed, [SAMPLE.email])

    def test_cold_boot_returns_to_launcher_then_reopens_only_the_play_listing(self):
        store = Store()
        tree = store.tree
        intents = []

        def boot():
            if len(intents) == 1:
                return page(node("Home"), pkg="com.android.launcher3")
            return tree()

        call = store.call

        def capture(method, path, payload=None):
            if payload == DETAIL:
                intents.append(payload)
            return call(method, path, payload)

        store.tree = boot
        store.call = capture
        store.driver().run(160)
        self.assertEqual(intents, [DETAIL, DETAIL])
        self.assertNotIn("manual", store.steps)
        self.assertEqual(store.typed, [SAMPLE.email, SAMPLE.password])
        self.assertEqual(store.current, "game")

    def test_temporary_missing_tree_does_not_require_manual_google_login(self):
        store = Store()
        tree = store.tree
        store.tree = lambda: dict(tree(), ui_error="unavailable") if store.clock < 32 else tree()
        store.driver().run(140)
        self.assertEqual(sum(payload == DETAIL for _, _, payload in store.calls), 1)
        self.assertNotIn("manual", store.steps)
        self.assertEqual(store.typed, [SAMPLE.email, SAMPLE.password])
        self.assertEqual(store.current, "game")

    def test_wrong_application_until_timeout_makes_no_gesture(self):
        store = Store()
        store.current = "other"
        with self.assertRaisesRegex(Unrecognized, "10 分鐘"):
            store.driver().run(45)
        self.assertEqual(store.steps[-1], "manual")
        self.assertFalse(any(path.endswith("/act") for _, path, _ in store.calls))

    def test_failure_after_password_never_retries(self):
        store = Store()

        def fail(s):
            if s.current == "listing":
                s.current = "failed"

        store.pause_hook = fail
        with self.assertRaises(Unrecognized):
            store.driver().run(60)
        self.assertEqual(store.steps[-1], "account")
        self.assertEqual(store.observed.count("failed"), 1)
        self.assertEqual(store.typed, [SAMPLE.email, SAMPLE.password])


class PlayTransportTests(SimpleTestCase):
    """Run the real provider rate limiter and request builder without a network."""

    def run_store(self, store, *, reject_secret=False):
        phone = Clousd("example", "new-id")
        base = "https://api.clousd.com/v1"

        def transport(method, url, **params):
            self.assertTrue(url.startswith(base + store.path + "/"))
            self.assertIs(params["allow_redirects"], False)
            self.assertEqual(params["timeout"], (6, 15))
            for text in (SAMPLE.email, SAMPLE.password):
                self.assertNotIn(text, url + str(params.get("params")))
            path = url[len(base) :]
            data = params["json"]
            if data and data.get("op") == "text":
                self.assertEqual(method, "POST")
                self.assertTrue(path.endswith("/act"))
                self.assertEqual(set(data), {"op", "text", "seq", "settle"})
                if reject_secret and data["text"] == SAMPLE.password:
                    return Mock(status_code=409, json=lambda: {"message": data["text"]})
            result = store.call(method, path, data)
            return Mock(status_code=200, json=lambda: result)

        driver = store.driver()
        driver.phone = phone
        with (
            patch("drapo.device.time") as clock,
            patch.object(phone.http, "request", side_effect=transport) as transport_spy,
        ):
            clock.time_ns.side_effect = lambda: int(store.clock * 1e9)
            clock.monotonic.side_effect = lambda: store.clock
            clock.sleep.side_effect = store.pause
            try:
                driver.run(600)
            finally:
                self.submissions = [
                    data["text"]
                    for item in transport_spy.call_args_list
                    if (data := item.kwargs.get("json")) and data["op"] == "text"
                ]
                phone.http.close()

    def test_provider_request_shape_and_limits(self):
        for path in ("fresh", "installed", "challenge", "already-installed-after-approval"):
            with self.subTest(path=path):
                store = Store(
                    challenge=path in ("challenge", "already-installed-after-approval"),
                    installed=path == "installed",
                )

                def approve(s):
                    if s.steps[-1] == "verify":
                        if path == "challenge":
                            s.current = "listing"
                        else:
                            s.current = "ready"
                            s.resume.set()

                store.pause_hook = approve
                self.run_store(store)
                self.assertEqual(store.steps[-1], "opened")
                self.assertEqual(
                    self.submissions, [] if path == "installed" else [SAMPLE.email, SAMPLE.password]
                )

    def test_safe_reads_recover_from_busy_but_writes_never_replay(self):
        for method, path, payload, expected in [
            ("GET", "/observe?w=160&ui=1", None, 2),
            ("POST", "/action", {"op": "installed"}, 2),
            ("POST", "/action", DETAIL, 1),
            ("POST", "/act", {"op": "text", "text": "test-only"}, 1),
        ]:
            with self.subTest(path=path, expected=expected), patch("drapo.device.time.sleep"):
                phone = Clousd("test", "example")
                phone.http.request = Mock(
                    side_effect=[
                        Mock(status_code=409),
                        Mock(status_code=200, json=lambda: {"ok": True}),
                    ]
                )
                if expected == 2:
                    self.assertTrue(phone.call(method, phone.path + path, payload)["ok"])
                else:
                    with self.assertRaises(RuntimeError):
                        phone.call(method, phone.path + path, payload)
                self.assertEqual(phone.http.request.call_count, expected)

    def test_stale_password_action_is_not_retried(self):
        store = Store()
        with self.assertRaises(Unrecognized) as err:
            self.run_store(store, reject_secret=True)
        self.assertEqual(self.submissions, [SAMPLE.email, SAMPLE.password])
        self.assertNotIn(SAMPLE.password, str(err.exception))
        self.assertEqual(store.current, "password")

    def test_frozen_sequence_or_moving_field_does_not_receive_text(self):
        for frozen in (True, False):
            with self.subTest(frozen=frozen):
                store = Store()
                store.current = "password"

                def changed():
                    if frozen:
                        store.seq = 1
                    data = password_page()
                    data["ui"][1]["b"][1] += store.seq % 2
                    return data

                store.tree = changed
                with self.assertRaises(Unrecognized):
                    self.run_store(store)
                self.assertEqual(self.submissions, [])
                self.assertFalse(any(path.endswith("/act") for _, path, _ in store.calls))


class AccountTests(TestCase):
    def setUp(self):
        fixtures(self)
        self.info = "/api/admin/google-play"
        self.open = self.info + "/open"

    def test_no_credentials_in_browser_or_python_fallback(self):
        self.assertEqual(self.client.get(self.info).status_code, 403)
        self.assertEqual(send(self.client, self.open, {"open": True}).status_code, 403)
        info = self.admin.get(self.info).json()
        self.assertEqual(info, {"status": "unavailable", "canConfigure": False, "window": False})
        self.assertEqual(send(self.admin, self.open, {"open": True}).status_code, 403)
        with self.assertRaises(play_account.ProfileUnavailable):
            play_account.load()
        with (
            patch("portal.play_account._supported", return_value=True),
            patch("portal.play_account.subprocess.Popen") as proc,
        ):
            for body in (
                {"open": 1},
                {"open": True, "email": SAMPLE.email},
                {"password": SAMPLE.password},
            ):
                self.assertEqual(send(self.admin, self.open, body).status_code, 400)
            self.assertEqual(
                send(self.admin, self.open, {"open": True}, REMOTE_ADDR="192.0.2.1").status_code, 403
            )
            with override_settings(LOCAL=False):
                self.assertEqual(send(self.admin, self.open, {"open": True}).status_code, 403)
            proc.assert_not_called()

    @patch("portal.play_account._window", None)
    @patch("portal.play_account.window_open", lambda: False)
    def test_only_admin_can_open_the_fixed_local_window(self):
        with (
            patch("portal.play_account._supported", return_value=True),
            patch("portal.play_account.subprocess.Popen") as proc,
        ):
            proc.return_value.poll.return_value = None
            self.assertEqual(send(self.admin, self.open, {"open": True}).json(), {"opened": True})
            self.assertEqual(send(self.admin, self.open, {"open": True}).status_code, 409)
            proc.assert_called_once()
            self.assertEqual(proc.call_args.args[0][1:], ["-m", "scripts.google_play"])

    def test_existing_finder_window_is_reported_without_launching_a_duplicate(self):
        with (
            patch("portal.play_account._supported", return_value=True),
            patch("portal.play_account.state", return_value="missing"),
            patch("portal.play_account.window_open", return_value=True),
            patch("portal.play_account.subprocess.Popen") as proc,
        ):
            self.assertTrue(self.admin.get(self.info).json()["window"])
            self.assertEqual(send(self.admin, self.open, {"open": True}).status_code, 409)
            proc.assert_not_called()

    def test_native_record_reads_through_buffer_then_clears_it(self):
        import ctypes

        raw = json.dumps(
            dict(email=SAMPLE.email, password=SAMPLE.password, standardTerms=False)
        ).encode()

        def record(buf, size):
            self.assertLess(len(raw), size)
            ctypes.memmove(buf, raw, len(raw))
            return len(raw)

        with (
            patch("portal.play_account._supported", return_value=True),
            patch("portal.play_account._library") as library,
        ):
            get = library.return_value.drapo_play_read
            get.side_effect = record
            self.assertEqual(play_account.load(), SAMPLE)
            self.assertFalse(any(get.call_args.args[0]))
            get.side_effect = lambda *args: -1
            with self.assertRaises(play_account.ProfileUnavailable):
                play_account.load()
