"""Offline D1 comparison experiments only. The portal never starts this worker."""

import json
import os
import socket
import subprocess
import time

from django.conf import settings
from drapo import system_one


class LocalModel:
    def __init__(self):
        self.process = None

    def start(self):
        root = settings.BASE_DIR / "private/system-one"
        binary = root / "bin/ollama"
        models = root / "models"
        manifest = models / "manifests/registry.ollama.ai/library/d1-omni/600m"
        if settings.TESTING or os.getenv("DRAPO_MODEL") == "off" or not manifest.is_file():
            return
        try:
            if (
                not binary.is_file()
                or binary.is_symlink()
                or binary.stat().st_mode & 0o022
                or binary.stat().st_uid != os.getuid()
            ):
                return
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            host = f"127.0.0.1:{port}"
            env = {
                "HOME": str(root / "home"),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "OLLAMA_MODELS": str(models),
                "OLLAMA_NO_CLOUD": "1",
                "OLLAMA_HOST": host,
                "OLLAMA_KEEP_ALIVE": "5m",
                "OLLAMA_NUM_PARALLEL": "1",
                "OLLAMA_MAX_LOADED_MODELS": "1",
            }
            self.process = subprocess.Popen(
                [str(binary), "serve"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            engine = system_one.Engine(port)
            for _ in range(50):
                time.sleep(0.1)
                if self.process.poll() is not None:
                    break
                try:
                    with engine.client.open(f"http://{host}/api/version", timeout=0.4) as r:
                        version = json.loads(r.read(512))["version"]
                except OSError:
                    continue
                if not version or self.process.poll() is not None:
                    break
                if engine.warm() and self.process.poll() is None:
                    system_one.engine = engine
                    print("System One 已就緒", system_one.MODEL, engine.calls, flush=True)
                    return
                break
        except (ValueError, KeyError, OSError, subprocess.SubprocessError):
            pass
        self.close()
        print("System One 未就緒，目前使用本機畫面辨識。", flush=True)

    def close(self):
        system_one.engine = None
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process = None
