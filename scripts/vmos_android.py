"""ADB forwarding in a dedicated container, only for the freshly ordered device."""
from contextlib import contextmanager
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from drapo.adb_runtime import Android
from scripts.vmos_trial import require


def tunnel_args(info, pad):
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
             "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=/trial/known_hosts",
             "-o", "HostKeyAlgorithms=+ssh-rsa", "-o", "PreferredAuthentications=password",
             "-o", "NumberOfPasswordPrompts=1", "-o", "ConnectTimeout=12",
             "-o", "ServerAliveInterval=15", "-p", port, "-L", f"127.0.0.1:18572:{remote}:{target}",
             user+"@"+host], info["key"])


def adb(*args):
    return subprocess.run(["adb", *args], check=True, capture_output=True, timeout=14).stdout


@contextmanager
def tunnel(info, pad):
    args, secret = tunnel_args(info, pad)
    serial = "127.0.0.1:18572"
    with tempfile.TemporaryDirectory() as folder:
        key = Path(folder)/"key"
        key.write_text(secret+"\n")
        helper = Path(__file__).with_name("vmos_askpass")
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, start_new_session=True,
                                env=dict(os.environ, SSH_ASKPASS=str(helper),VMOS_SSH_PASSFILE=str(key),
                                         SSH_ASKPASS_REQUIRE="force", DISPLAY=":0"))
        try:
            for _ in range(15):
                time.sleep(1)
                if proc.poll() is not None:
                    reason = proc.stderr.read().lower()
                    for marker in ("bad owner","permission denied","refused","not known",
                                   "host key verification","no matching","no user","not found",
                                   "connection closed","timed out","bad configuration","askpass",
                                   "unreachable","connection reset","invalid user"):
                        if marker.encode() in reason:
                            print("SSH",marker,flush=True)
                            break
                    raise ConnectionError("SSH failed")
                if adb("connect",serial).strip() in (b"connected to "+serial.encode(),
                                                      b"already connected to "+serial.encode()):
                    break
            else:
                raise TimeoutError
            key.unlink(missing_ok=True)
            require(adb("-s",serial,"get-state").strip() == b"device")
            identity = adb("-s",serial,"shell","settings","get","secure","android_id").strip()
            require(re.fullmatch(rb"[a-fA-F0-9]{8,32}",identity))
            yield Android(serial, identity.decode())
        finally:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            subprocess.run(["adb","disconnect",serial],timeout=8,capture_output=True)


@contextmanager
def connect(trial, report):
    trial.ready()
    pad = trial.pad
    report("正在為新機建立專用 ADB 連線。")
    try:
        trial.post("openOnlineAdb", padCodes=[pad], openStatus=1)
        time.sleep(4)
        info = trial.post("adb", padCode=pad, enable=True, expireMinutes=1440)
        with tunnel(info,pad) as phone:
            phone.pin()
            report("正在核對遊戲安裝狀態和 720 × 1600 畫面。")
            if not phone.cmd("shell","wm","size").strip().endswith(b"720x1600"):
                phone.cmd("shell","wm","size","720x1600")
            time.sleep(3)
            phone.ready()
            require(phone.size == (720,1600))
            phone.image()
            yield phone
    finally:
        try:
            trial.post("adb",padCode=pad,enable=False)
        finally:
            trial.post("openOnlineAdb",padCodes=[pad],openStatus=0)
        print("ADB closed", flush=True)
