"""Optional macOS smoke test. Creates and stops a disposable AVD, no game or account."""

import asyncio
import os
from pathlib import Path
import socket
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
import time

from drapo.adb_runtime import Android
from drapo.stream import as_frame

SDK = Path.home() / "Library/Android/sdk"
IMAGE = "system-images/android-33/google_apis/arm64-v8a/"
EMU = SDK / "emulator/emulator"
ADB = SDK / "platform-tools/adb"


def port():
    for n in range(5584, 5559, -2):
        with socket.socket() as a, socket.socket() as b:
            try:
                a.bind(("127.0.0.1", n))
                b.bind(("127.0.0.1", n + 1))
                return n
            except OSError:
                continue
    raise RuntimeError("No separate emulator ports")


async def frames(device):
    times = []
    for args in [("screencap", "-p")]:
        elapsed = []
        for _ in range(4):
            start = time.monotonic()
            data = device.cmd("exec-out", *args)
            elapsed.append(round((time.monotonic() - start) * 1000))
        print(args, "bytes", len(data), "ms", elapsed, flush=True)
    async with device.video() as stream:
        for n in range(16):
            i, video, at = await stream.get(n, timeout=2.0)
            f = as_frame(video, 1080, 2400, i)
            assert f.image.shape == (1200, 540, 3)
            times.append(round(1000 * (time.monotonic() - at)))
            assert f.image[90:1080].std() > 8, "Blank emulator image"
    print(
        "16 frames, capture plus conversion ms",
        min(times),
        median(times),
        max(times),
        "dropped",
        stream.dropped,
        flush=True,
    )


def main():
    if not (SDK / IMAGE / "system.img").is_file():
        raise SystemExit("Local Android 33 test image missing")
    with TemporaryDirectory(prefix="drapo-avd-") as d:
        home = Path(d)
        avd = home / "avd"
        target = avd / "DrapoTest.avd"
        target.mkdir(parents=True)
        (avd / "DrapoTest.ini").write_text(f"avd.ini.encoding=UTF-8\npath={target}\ntarget=android-33\n")
        gpu = os.environ.get("DRAPO_TEST_GPU", "host")
        (target / "config.ini").write_text(
            f"""AvdId=DrapoTest
avd.ini.displayname=DrapoTest
abi.type=arm64-v8a
image.sysdir.1={IMAGE}
tag.id=google_apis
tag.display=Google APIs
hw.cpu.arch=arm64
hw.cpu.ncore=2
hw.lcd.width=540
hw.lcd.height=1200
hw.lcd.density=213
hw.ramSize=2048
hw.keyboard=yes
hw.camera.back=none
hw.camera.front=none
hw.gpu.enabled=yes
hw.gpu.mode={gpu}
disk.dataPartition.size=2G
skin.dynamic=yes
showDeviceFrame=no
"""
        )
        n = port()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = str(sock.getsockname()[1])
        os.environ.update(
            ANDROID_HOME=str(SDK),
            ANDROID_SDK_ROOT=str(SDK),
            ANDROID_AVD_HOME=str(avd),
            ANDROID_USER_HOME=str(home / ".android"),
            HOME=str(home),
            ANDROID_SDK_HOME=str(home),
            ANDROID_EMULATOR_HOME=str(home / ".android"),
            ANDROID_ADB_SERVER_PORT=server,
            ADB_SERVER_SOCKET="tcp:127.0.0.1:" + server,
        )
        (home / ".android").mkdir(exist_ok=True)

        # Never start / stop the user's normal ADB server or reuse another emulator.
        def adb(*args):
            return subprocess.run([str(ADB), "-P", server, *args], capture_output=True, timeout=8)

        adb("start-server").check_returncode()
        proc = None
        try:
            with (home / "test.log").open("w") as log:
                proc = subprocess.Popen(
                    [
                        str(EMU),
                        "-avd",
                        "DrapoTest",
                        "-no-window",
                        "-no-audio",
                        "-no-snapshot",
                        "-no-boot-anim",
                        "-gpu",
                        gpu,
                        "-port",
                        str(n),
                        "-dns-server",
                        "127.0.0.1",
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                serial = f"emulator-{n}"
                t = time.monotonic()
                while time.monotonic() - t < 115:
                    if proc.poll() is not None:
                        raise RuntimeError("AVD closed")
                    out = adb("-s", serial, "shell", "getprop", "sys.boot_completed")
                    if out.stdout.strip() == b"1":
                        break
                    time.sleep(1)
                else:
                    raise RuntimeError("AVD boot timeout")
                print("Disposable AVD boot seconds", round(time.monotonic() - t), flush=True)
                android_id = adb(
                    "-s", serial, "shell", "settings", "get", "secure", "android_id"
                ).stdout.strip()
                assert len(android_id) == 16
                device = Android(serial, android_id.decode("ascii"))
                device.bin = str(ADB)
                device.pin()
                # Use Settings on this disposable AVD to avoid benchmarking a blank boot screen.
                adb(
                    "-s", serial, "shell", "settings", "put", "system", "screen_off_timeout", "600000"
                ).check_returncode()
                adb("-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP").check_returncode()
                time.sleep(4)
                adb(
                    "-s", serial, "shell", "am", "start", "-a", "android.settings.SETTINGS"
                ).check_returncode()
                time.sleep(10)
                print("Settings foreground", device.foreground() == "com.android.settings", flush=True)
                assert device.foreground() == "com.android.settings"
                try:
                    device.ready()
                except RuntimeError as err:
                    assert "Google Play" in str(err), str(err)
                else:
                    raise RuntimeError("Expected blank test device")
                try:
                    device.check_game()
                except RuntimeError:
                    pass
                else:
                    raise RuntimeError("Accepted unknown package")
                print("Pinned, missing game and unrelated foreground rejected", flush=True)
                for _ in range(24):
                    if device.image()[90:1080].std() > 8:
                        break
                    time.sleep(1)
                else:
                    raise RuntimeError("Settings failed to render")
                asyncio.run(frames(device))
        except Exception:
            if (home / "test.log").exists():
                print("AVD exit", proc.poll() if proc else None)
                print(
                    [
                        line[:160]
                        for line in (home / "test.log").read_text(errors="replace").splitlines()
                        if len(line) < 300 and "key" not in line.lower() and "token" not in line.lower()
                    ][-12:]
                )
            raise
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            adb("kill-server")
            print("Test emulator and private ADB server stopped", flush=True)


if __name__ == "__main__":
    main()
