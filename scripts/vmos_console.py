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
        self.lock = threading.Lock()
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
        with self.lock:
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
        self.message = status
        print(time.strftime("%H:%M:%S"), status, flush=True)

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
            self.done = True


def routes(offer):
    from django.urls import path
    from portal import accounts, views
    from portal.http import api

    @api(admin=True)
    def status(request):
        return offer.status()

    @api("POST", admin=True)
    def start(request):
        return offer.accept(request.data)

    def asset(request, name="index.html"):
        response = views.asset(request, name)
        if name == "app.js":
            source = response.content.rstrip()
            footer = b"start().then(tick)"
            if not source.endswith(footer):
                raise RuntimeError("unexpected Console boot script")
            response.content = source[:-len(footer)] + Path(__file__).with_suffix(".js").read_bytes()
        return response

    return (
        path("", asset), path("assets/<str:name>", asset),
        path("api/session", accounts.state), path("api/activate", accounts.redeem),
        path("api/login", accounts.sign_in), path("api/logout", accounts.sign_out),
        path("api/trial", status), path("api/trial/start", start),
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
            server.close()


if __name__ == "__main__":
    main()
