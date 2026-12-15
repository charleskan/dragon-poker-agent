"""Browser acceptance run. Separate server and throwaway database, no phone."""

import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    os.umask(0o077)
    os.chdir(Path(__file__).resolve().parents[1])
    with TemporaryDirectory(prefix="drapo-check-") as tmp:
        (Path(tmp) / "devices.json").write_text(
            '{"adb":[{"serial":"emulator-5540","label":"Test AVD","android_id":"f940b0623c1a3309"}]}'
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {
            **os.environ,
            "DRAPO_WEB_STATE": tmp,
            "DRAPO_ORIGIN": f"http://127.0.0.1:{port}",
            "DRAPO_TESTING": "1",
            "DRAPO_PYTHON": sys.executable,
        }
        env.pop("CLOUSD_API_KEY", None)
        launch = [sys.executable, "-m", "portal.launch"]
        subprocess.run([*launch, "--no-browser"], env=env, check=True)
        try:
            subprocess.run(["node", "scripts/check_web.cjs"], env=env, timeout=160, check=True)
        finally:
            subprocess.run([*launch, "--stop"], env=env, check=True)


if __name__ == "__main__":
    main()
