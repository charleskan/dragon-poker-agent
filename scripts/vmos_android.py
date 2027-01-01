import asyncio
from contextlib import asynccontextmanager, contextmanager
import ipaddress
import os
from pathlib import Path
import re
from queue import LifoQueue
import subprocess
import tempfile
import threading
import time

from drapo.adb_runtime import Android
from drapo.device import PACKAGE
from portal.vmos import require


_ports = LifoQueue()
for _port in range(18575, 18571, -1):
    _ports.put(_port)
_adb_start = threading.Lock()
_LIVE_CHECK = r"""device=$(settings get secure android_id) && [ "${#device}" -le 32 ] &&
focus=$({ dumpsys window && echo FOCUS_OK; } | grep -E '^[[:space:]]*mCurrentFocus=|^FOCUS_OK$') &&
[ "${#focus}" -le 990 ] && printf '%s\n%s\n' "$device" "$focus" """


@contextmanager
def local_port():
    port = _ports.get_nowait()
    try:
        yield port
    finally:
        _ports.put(port)


def child_env():
    return {k: os.environ[k] for k in ("HOME", "LANG", "PATH", "TMPDIR") if k in os.environ}


class V08(Android):

    deadline = None
    screen_log = None
    live_guard = None

    def _check_input(self):
        if self.live_guard is None:
            return super()._check_input()
        try:
            result = self.cmd("shell", _LIVE_CHECK)
            if isinstance(result, bytes) and len(result) <= 1024:
                device, focus, done = result.splitlines()
                match = re.fullmatch(rb"[ \t]*mCurrentFocus=Window\{[\w \t]+ ([\w.]+)/[\w.$]+\}", focus)
                if (done == b"FOCUS_OK" and device and device.decode("ascii") == self.android_id
                        and match and match[1] == PACKAGE.encode()):
                    return
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        if self.screen_log:
            self.screen_log.remember(None)
        raise RuntimeError("Live video device or foreground changed")

    def act(self, action, *, frame=None, before_input=None):
        guard = self.live_guard
        if guard is None:
            return super().act(action, frame=frame, before_input=before_input)
        if action.get("op") not in ("tap", "swipe", "back"):
            raise RuntimeError("Unsupported live video input")
        started = time.monotonic()

        def verify():
            checked = time.monotonic()
            if guard.authorize() is not True:
                raise RuntimeError("Live video input not authorized")
            authorized = time.monotonic()
            counts = getattr(self.screen_log, "counts", None)
            if isinstance(counts, dict):
                counts["live_prepares"] = counts.get("live_prepares", 0) + 1
                counts["live_check_ms"] = counts.get("live_check_ms", 0) + round(1000 * (checked - started))
                counts["live_auth_ms"] = counts.get("live_auth_ms", 0) + round(1000 * (authorized - checked))
                captured = getattr(frame, "captured", None)
                if type(captured) in (float, int) and 0 <= captured <= authorized:
                    counts["live_frames"] = counts.get("live_frames", 0) + 1
                    counts["live_frame_ms"] = counts.get("live_frame_ms", 0) + round(1000 * (authorized - captured))
            if before_input is not None:
                before_input()
            if guard.is_set() or guard.ended.is_set():
                raise RuntimeError("Live video ended")

        return super().act(action, frame=frame, before_input=verify)

    def foreground(self):
        package = super().foreground()
        if self.screen_log and package != PACKAGE:
            self.screen_log.remember(None)
        return package

    def image(self):
        image = super().image()
        if self.screen_log:
            self.screen_log.remember(image)
        return image

    def cmd(self, *args):
        if self.deadline and time.monotonic() >= self.deadline:
            raise TimeoutError("VMOS lease ending")
        return subprocess.run([self.bin, "-s", self.name, *map(str, args)],
                              capture_output=True, check=True, timeout=8, env=child_env()).stdout

    @asynccontextmanager
    async def video(self):
        import av
        from drapo.stream import Latest

        await asyncio.to_thread(self.check_game)
        require(self.size == (720, 1600))
        loop = asyncio.get_running_loop()
        latest = Latest()
        latest.recording = time.monotonic(), 175
        proc = subprocess.Popen(
            [self.bin, "-s", self.name, "exec-out", "screenrecord", "--output-format=h264",
             "--size", "540x1200", "--bit-rate", "5000000", "--time-limit", str(latest.recording[1]), "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_env(),
        )
        finished = threading.Event()

        def deliver(frame, arrival):
            if finished.is_set():
                return
            if time.monotonic() - arrival > .32:
                latest.dropped += 1
                return
            latest.put(frame, arrival)

        def drain():
            try:
                decoder = av.CodecContext.create("h264", "r")
                decoder.thread_count = 1
                while not finished.is_set():
                    data = proc.stdout.read1(65536)
                    arrival = time.monotonic()
                    if not data:
                        break
                    newest = None
                    for packet in decoder.parse(data):
                        for frame in decoder.decode(packet):
                            if (frame.width, frame.height) != (540, 1200):
                                return
                            newest = frame
                    if newest is not None:
                        loop.call_soon_threadsafe(deliver, newest, arrival)
            except (OSError, ValueError, av.FFmpegError):
                pass
            finally:
                if not finished.is_set():
                    loop.call_soon_threadsafe(latest.close, "V08 video ended")

        thread = threading.Thread(target=drain, name="v08-video", daemon=True)
        thread.start()
        try:
            yield latest
        finally:
            finished.set()
            if proc.poll() is None:
                proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 3)
            except subprocess.TimeoutExpired:
                proc.kill()
                await asyncio.to_thread(proc.wait, 3)
            await asyncio.to_thread(thread.join, 3)
            proc.stdout.close()


def tunnel_args(info, pad, port_local=18572, known_hosts="/trial/known_hosts"):
    if isinstance(info, list):
        info, = info
    require(info["padCode"] == pad and info["enable"] is True)
    match = re.fullmatch(
        r"ssh\s+(?:-[a-zA-Z]{1,40}=\+?[a-zA-Z0-9-]{1,40}\s+)?"
        r"([a-zA-Z0-9_.][a-zA-Z0-9_.-]{0,150})@([0-9.]+)\s+-p\s+(\d+)\s+"
        r"-L\s+\d+:(adb-proxy|localhost):(\d+)\s+-(?:Nf|fN|N)", info["command"].strip())
    require(match)
    user, host, port, remote, target = match.groups()
    require(ipaddress.IPv4Address(host).is_global and 0 < int(port) <= 65535 and
            0 < int(target) <= 65535 and re.fullmatch(r"[!-~]{8,4096}", info["key"]))
    return (["ssh", "-F", "/dev/null", "-N", "-T", "-o", "ExitOnForwardFailure=yes",
             "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={known_hosts}",
             "-o", "HostKeyAlgorithms=+ssh-rsa", "-o", "PreferredAuthentications=password",
             "-o", "NumberOfPasswordPrompts=1", "-o", "ConnectTimeout=12",
             "-o", "ServerAliveInterval=15", "-p", port, "-L", f"127.0.0.1:{port_local}:{remote}:{target}",
             user+"@"+host], info["key"])


def adb(*args):
    return subprocess.run(["adb", *args], check=True, capture_output=True, timeout=14, env=child_env()).stdout


@contextmanager
def tunnel(info, pad, *, production=False, stage=lambda name: None):
    with local_port() as port, tempfile.TemporaryDirectory() as folder:
        hosts = str(Path(folder)/"known_hosts") if production else "/trial/known_hosts"
        stage("SSH 參數核對")
        args, secret = tunnel_args(info, pad, port, hosts)
        stage("ADB 啟動")
        serial = f"127.0.0.1:{port}"
        with _adb_start:
            adb("start-server")
        key = Path(folder)/"key"
        key.write_text(secret+"\n")
        helper = Path(__file__).with_name("vmos_askpass")
        stage("SSH 連線")
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, start_new_session=True,
                                env=dict(child_env(), SSH_ASKPASS=str(helper),VMOS_SSH_PASSFILE=str(key),
                                         SSH_ASKPASS_REQUIRE="force", DISPLAY=":0"))
        try:
            for _ in range(15):
                time.sleep(1)
                if proc.poll() is not None:
                    stage("SSH 連線")
                    reason = proc.stderr.read().lower()
                    for marker in ("bad owner","permission denied","refused","not known",
                                   "host key verification","no matching","no user","not found",
                                   "connection closed","timed out","bad configuration","askpass",
                                   "unreachable","connection reset","invalid user"):
                        if marker.encode() in reason:
                            print("SSH",marker,flush=True)
                            break
                    raise ConnectionError("SSH failed")
                stage("ADB 連線")
                if adb("connect",serial).strip() in (b"connected to "+serial.encode(),
                                                      b"already connected to "+serial.encode()):
                    break
            else:
                raise TimeoutError
            key.unlink(missing_ok=True)
            require(adb("-s",serial,"get-state").strip() == b"device")
            stage("裝置身份核對")
            identity = adb("-s",serial,"shell","settings","get","secure","android_id").strip()
            require(re.fullmatch(rb"[a-fA-F0-9]{8,32}",identity))
            yield V08(serial, identity.decode())
        finally:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stderr.close()
            subprocess.run(["adb","disconnect",serial],timeout=8,capture_output=True,env=child_env())


@contextmanager
def connect(trial, report, *, preserve_geometry=False, production=False):
    trial.adb_closed = False
    trial.connection_stage = "上線核對"
    trial.ready()
    pad = trial.pad
    report("正在為已核對的 V08 建立專用 ADB 連線。")
    try:
        trial.connection_stage = "開啟連線"
        trial.post("openOnlineAdb", padCodes=[pad], openStatus=1)
        if production:
            require(not trial.stop.wait(4))
        else:
            time.sleep(4)
        trial.connection_stage = "取得連線資料"
        info = trial.post("adb", padCode=pad, enable=True, expireMinutes=360 if production else 1440)
        trial.connection_stage = "ADB 連線"
        with tunnel(info, pad, production=production,
                    stage=lambda value: setattr(trial, "connection_stage", value)) as phone:
            trial.connection_stage = "裝置身份核對"
            phone.pin()
            trial.connection_stage = "安裝或畫面核對"
            report("正在核對遊戲安裝狀態和 720 × 1600 畫面。")
            if not preserve_geometry and not phone.cmd("shell","wm","size").strip().endswith(b"720x1600"):
                phone.cmd("shell","wm","size","720x1600")
            time.sleep(3)
            phone.ready()
            require(phone.size == (720,1600))
            if not production:
                phone.image()
            yield phone
    finally:
        try:
            trial.post("adb",padCode=pad,enable=False)
        finally:
            trial.post("openOnlineAdb",padCodes=[pad],openStatus=0)
        trial.adb_closed = True
        print("ADB closed", flush=True)
