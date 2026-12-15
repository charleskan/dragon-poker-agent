"""Loopback-only local service. No daemon installation, cloud calls or scheduled work."""

import argparse
import fcntl
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler

os.umask(0o077)
os.chdir(Path(__file__).resolve().parents[1])
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "portal.settings")

import django
from django.conf import settings
from django.core.management import call_command
from django.core.wsgi import get_wsgi_application

HOST = "127.0.0.1"
ready_url = settings.ORIGIN + "/healthz"
pidfile = settings.STATE / "server.pid"


def serve():
    from waitress import create_server

    with (settings.STATE / "server.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("這個資料庫已有網頁服務運作中。")
        application = get_wsgi_application()
        call_command("migrate", interactive=False, verbosity=0)
        from .initialize import initialize
        from . import jobs

        initialize()
        jobs.recover()
        options = {}
        port = (
            urlsplit(settings.ORIGIN).port
            if settings.LOCAL
            else int(os.environ.get("DRAPO_PORT", "8731"))
        )
        if not settings.LOCAL:
            options.update(trusted_proxy=HOST, trusted_proxy_headers={"x-forwarded-proto"})
        server = create_server(
            application,
            host=HOST,
            port=port,
            threads=8,
            channel_timeout=80,
            max_request_body_size=72_050_000,
            ident="Drapo",
            **options,
        )

        def leave(*_):
            raise KeyboardInterrupt()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, leave)
        pidfile.write_text(str(os.getpid()))
        print("Drapo 已啟動", settings.ORIGIN, flush=True)
        logging.disable(logging.WARNING)
        try:
            server.run()
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, signal.SIG_IGN)
            server.close()
            jobs.shutdown()
            pidfile.unlink(missing_ok=True)
            print("Drapo 已停止", flush=True)


def ready():
    from .views import proof

    challenge = secrets.token_hex(24)
    try:
        with build_opener(ProxyHandler({})).open(
            ready_url + "?challenge=" + challenge, timeout=1
        ) as response:
            if response.url.split("?")[0] != ready_url:
                return False
            answer = json.loads(response.read(256)).get("proof", "")
        return hmac.compare_digest(proof(challenge), answer)
    except (ValueError, TypeError, AttributeError, OSError):
        return False


def open_local(*, stop=False, no_browser=False):
    if not settings.LOCAL:
        raise SystemExit("HTTPS 模式請在伺服器執行 .venv/bin/python -m portal.launch --serve。")
    django.setup()
    if stop:
        if not ready() or not pidfile.exists():
            raise SystemExit("沒有找到這個網頁服務。")
        pid = int(pidfile.read_text())
        if pid <= 1:
            raise SystemExit("未能核對服務，未停止任何程式。")
        os.kill(pid, signal.SIGTERM)
        print("正在等候執行中的工作結束並關機。", flush=True)
        while pidfile.exists() and pidfile.read_text() == str(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.5)
        print("網頁服務已結束。")
        return
    if not ready():
        with (settings.STATE / "server.log").open("ab") as logfile:
            proc = subprocess.Popen(
                [sys.executable, "-m", "portal.launch", "--serve"],
                stdin=subprocess.DEVNULL,
                stdout=logfile,
                stderr=logfile,
                start_new_session=True,
                close_fds=True,
            )
        for _ in range(240):
            if ready():
                break
            if proc.poll() is not None:
                break
            time.sleep(0.25)
        if not ready():
            raise SystemExit("未能啟動網頁，請查看私有資料夾內的 server.log。")
    if not no_browser:
        from .initialize import local_start

        # Never print a first-login token, including when LaunchServices fails.
        opened = subprocess.run(["/usr/bin/open", local_start()], capture_output=True)
        if opened.returncode:
            raise SystemExit("無法開啟預設瀏覽器，請再開 Web.command。")
    print("Drapo 網頁版", settings.ORIGIN, "。停止網頁服務請使用 StopWeb.command。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--serve", action="store_true")
    group.add_argument("--stop", action="store_true")
    group.add_argument("--no-browser", action="store_true")
    opts = parser.parse_args()
    if opts.serve:
        serve()
    else:
        open_local(stop=opts.stop, no_browser=opts.no_browser)
