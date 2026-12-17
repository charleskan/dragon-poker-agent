"""Isolated, single-order local Console. No changes to deployed Django URLs."""
import argparse
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
from contextlib import nullcontext
import tempfile
import threading
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


INDEX = """<!doctype html>
<html lang="zh-HK"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Drapo · VMOS 本機測試</title>
<link rel="icon" href="/assets/mark.svg">
<link rel="stylesheet" href="/assets/style.css">
<script src="/assets/trial.js" defer></script>
</head><body>
<main class="auth"><div class="auth-card">
  <div class="poster paint" aria-hidden="true">
    <span class="slash"></span><div class="poster-word">DRAPO</div>
    <img class="mascot" width="576" height="576" src="/assets/hero.webp"
         srcset="/assets/hero.webp 576w, /assets/hero-hd.webp 976w" sizes="(max-width: 800px) 192px, 520px" alt="">
    <div class="poster-copy"><b>冒險控制台</b><span>VMOS / LOCAL TEST</span></div>
  </div>
  <section class="bind-body">
    <div class="brand"><img src="/assets/mark.svg" width="42" height="42" alt=""><b>DRAPO</b></div>
    <small id="mode" class="kicker">VMOS 本機測試</small>
    <div id="trial"><noscript>請啟用 JavaScript 後再開啟本機測試。</noscript></div>
    <p id="message" role="status">正在核對本機登入…</p>
  </section>
</div></main>
</body></html>"""


def check_values(values):
    if (type(values) != list or len(values) != 2 or
            any(type(v) != str or not 1 <= len(v) <= 96 or "%s" in v or
                not all(33 <= ord(c) <= 126 for c in v) for v in values)):
        raise ValueError("invalid game transfer")
    return values


class Offer:
    def __init__(self, live, *, after_transfer=False):
        self.live = live
        self.after_transfer = after_transfer
        self.changed = threading.Condition()
        self.closing = False
        self.private = None
        if not after_transfer:
            self.private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            self.public = base64.b64encode(self.private.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )).decode()
        self.token = secrets.token_urlsafe(32)
        self.expires = time.monotonic() + 1800
        self.started = self.done = False
        self.message = "等候本機 Console 提交"
        self.cipher = None

    def status(self):
        data = dict(live=self.live, done=self.done, message=self.message,
                    afterTransfer=self.after_transfer,
                    resume=self.after_transfer or os.getenv("DRAPO_VM_RESUME")=="1")
        if not self.started and time.monotonic() < self.expires:
            data["token"] = self.token
            if not self.after_transfer:
                data["publicKey"] = self.public
        elif not self.started:
            data.update(done=True, message="表單已到期，沒有下單。")
        return data

    def decrypt(self):
        raw = self.private.decrypt(self.cipher, padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=self.token.encode()))
        return check_values(json.loads(raw))

    def take(self):
        try:
            if time.monotonic() >= self.expires:
                raise TimeoutError
            return self.decrypt()
        finally:
            self.clear()

    def clear(self):
        self.private = self.cipher = None

    def accept(self, data):
        from portal.http import Problem
        with self.changed:
            if self.started or time.monotonic() >= self.expires:
                raise Problem("今次工作已提交或過期，請重新載入。", 409)
            if self.after_transfer:
                if (not isinstance(data, dict) or set(data) != {"token", "confirmed", "action"}
                        or data["token"] != self.token or data["confirmed"] is not True
                        or data["action"] != "resume923"):
                    raise Problem("只接受本次原機續跑確認，不接受引繼資料。")
                return self.start("正在核對原機及下載狀態。")
            try:
                if (set(data) != {"token", "confirmed", "cipher"} or data["confirmed"] is not True
                        or data["token"] != self.token or type(data["cipher"]) != str
                        or len(data["cipher"]) != 512):
                    raise ValueError
                self.cipher = base64.b64decode(data["cipher"], validate=True)
                # Authenticate and validate before charging. Keep only ciphertext while provisioning.
                self.decrypt().clear()
            except (ValueError, TypeError):
                self.cipher = None
                raise Problem("無法驗證引繼資料，沒有下單。") from None
            return self.start("已加密接收，正在核對訂單條件。")

    def start(self, message):
        self.started = True
        self.expires = time.monotonic() + 1200
        self.report(message)
        threading.Thread(target=self.run, daemon=False).start()
        return self.status()

    def report(self, status):
        with self.changed:
            self.message = status
            self.changed.notify_all()
        print(time.strftime("%H:%M:%S"), status, flush=True)

    def events(self):
        """Only send display text for this one job. Never serialize its offer."""
        previous = None
        deadline = time.monotonic() + 60
        while (remaining := deadline - time.monotonic()) > 0:
            with self.changed:
                updated = self.changed.wait_for(
                    lambda: self.closing or self.done or self.message != previous,
                    timeout=min(10, remaining),
                )
                if self.closing:
                    return
                previous, done = self.message, self.done
            if updated:
                yield "data: " + json.dumps({"message": previous, "done": done}) + "\n\n"
                if done:
                    return
            else:
                yield ": ping\n\n"

    def close_streams(self):
        with self.changed:
            self.closing = True
            self.changed.notify_all()

    def run(self):
        try:
            if self.live:
                from scripts.vmos_trial import execute
                execute(self)
            elif self.after_transfer:
                self.report("離線演練通過，沒有連接手機或送出引繼。")
            else:
                self.take().clear()
                self.report("離線演練通過，沒有下單。")
        except Exception as exc:
            # Never emit exception text, device output or form data.
            import traceback
            frames = traceback.extract_tb(exc.__traceback__)
            print(type(exc).__name__, [(Path(f.filename).name, f.lineno) for f in frames], flush=True)
            self.report("已停止，不會重試。上一步為「" + self.message + "」")
        finally:
            self.clear()
            with self.changed:
                self.done = True
                self.changed.notify_all()


def routes(offer):
    from django.http import HttpResponse, StreamingHttpResponse
    from django.urls import path
    from django.views.decorators.http import require_GET, require_safe
    from portal import accounts, views
    from portal.http import api, error

    @api(admin=True)
    def status(request):
        return offer.status()

    @api("POST", admin=True)
    def start(request):
        return offer.accept(request.data)

    @require_GET
    def events(request):
        if not request.user.is_authenticated:
            return error("請先登入。", 401)
        if not request.user.is_superuser:
            return error("只有管理員可以查看。", 403)
        if not offer.started:
            return error("尚未開始工作。", 409)
        return StreamingHttpResponse(offer.events(), content_type="text/event-stream")

    @require_safe
    def index(request):
        return HttpResponse(INDEX)

    @require_safe
    def script(request):
        return HttpResponse(Path(__file__).with_suffix(".js").read_bytes(),
                            content_type="text/javascript; charset=utf-8")

    return (
        path("", index), path("assets/trial.js", script),
        *(path("assets/" + name, views.asset, {"name": name})
          for name in ("style.css", "mark.svg", "hero.webp", "hero-hd.webp")),
        path("api/session", accounts.state), path("api/activate", accounts.redeem),
        path("api/trial", status), path("api/trial/start", start), path("api/trial/events", events),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--after-transfer", action="store_true")
    args = parser.parse_args()
    if os.getenv("DRAPO_COMPONENT") or os.getenv("DRAPO_TESTING"):
        raise SystemExit("Local launcher only")
    os.umask(0o077)
    container = os.getenv("DRAPO_VM_CONTAINER") == "1"
    if args.live and not container:
        raise SystemExit("Live trials require the VMOS container")
    with (nullcontext("/tmp/drapo-vmos") if container else
          tempfile.TemporaryDirectory(prefix="drapo-vmos-")) as state:
        port = 18739 if args.live else 18738
        os.environ.update(DJANGO_SETTINGS_MODULE="portal.settings", DRAPO_WEB_STATE=state,
                          DRAPO_ORIGIN=f"http://127.0.0.1:{port}")
        from django.conf import settings
        from django.core.management import call_command
        from django.core.wsgi import get_wsgi_application
        from waitress import create_server
        app = get_wsgi_application()
        if not settings.LOCAL or settings.CLOUD or settings.STATE != Path(state).resolve():
            raise SystemExit("Unexpected Django environment")
        from django.contrib.auth.models import User
        from portal.initialize import local_start
        call_command("migrate", interactive=False, verbosity=0)
        User.objects.create_superuser(username="admin", password=None)
        offer = Offer(args.live, after_transfer=args.after_transfer)
        settings.ROOT_URLCONF = routes(offer)
        server = create_server(app, host="0.0.0.0" if container else "127.0.0.1", port=port, threads=3,
                               max_request_body_size=4096, ident="Drapo")
        print("本機測試", settings.ORIGIN, flush=True)
        try:
            if args.live:
                from scripts.vmos_trial import preflight
                preflight(after_transfer=offer.after_transfer)
            if container:
                print("Console ready", flush=True)
                server.run()
            else:
                def serve():
                    try:
                        server.run()
                    except (ValueError, OSError):
                        if not offer.done:
                            raise
                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                flags = ["--after-transfer"] if offer.after_transfer else []
                subprocess.run(["node", "scripts/vmos_console_test.cjs", *flags], input=local_start(),
                               text=True, check=True, timeout=60)
                if not offer.done or not offer.message.startswith("離線演練通過"):
                    raise RuntimeError("Offline run failed")
        finally:
            offer.close_streams()
            server.close()


if __name__ == "__main__":
    main()
