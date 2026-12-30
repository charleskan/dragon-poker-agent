from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import time

from scripts.vmos_android import child_env
from portal.vmos import require

SERVER = Path("/trial/scrcpy-server-v3.3.3")
DIGEST = "7e70323ba7f259649dd4acce97ac4fefbae8102b2c6d91e2e7be613fd5354be0"


class Paste:
    def __init__(self, channel):
        self.channel = channel
        self.sequence = 0

    def write(self, text, paste):
        data = text.encode("utf8")
        self.sequence += 1
        self.channel.sendall(struct.pack(">BQ?I",9,self.sequence,paste,len(data))+data)
        ack = b""
        while len(ack)<9:
            packet = self.channel.recv(9-len(ack))
            require(packet)
            ack += packet
        require(ack==struct.pack(">BQ",1,self.sequence))

    def __call__(self, text):
        try:
            self.write(text,True)
            time.sleep(.7)
        finally:
            self.write("",False)


@contextmanager
def clipboard(phone, server=None):
    with _channel(phone, server or SERVER, video=False) as channel:
        yield Paste(channel)


class VideoClosedError(RuntimeError):
    pass


def video_channel(phone):
    return _channel(phone, Path("/app/scrcpy-server"), video=True)


def _stop(proc, video):
    try:
        code = proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
            raise
        if video:
            raise
    else:
        if video:
            require(type(code) is int and code >= 0)


@contextmanager
def _socket(proc, local, video):
    until = time.monotonic()+9
    for _ in range(18):
        time.sleep(.45)
        require(proc.poll() is None)
        timeout = min(6,until-time.monotonic()) if video else 6
        if timeout <= 0:
            break
        with socket.create_connection(("127.0.0.1",int(local)),timeout=timeout) as channel:
            if video:
                channel.settimeout(max(.01, min(6,until-time.monotonic())))
            if channel.recv(1)==b"\x00":
                if video:
                    channel.settimeout(6)
                yield channel
                return
    raise TimeoutError


@contextmanager
def _channel(phone, server, *, video):
    mode = (["video=true","control=false","video_codec=h264","send_codec_meta=true",
             "send_frame_meta=true","max_fps=20","video_bit_rate=5000000"] if video else
            ["video=false","control=true"])
    with ExitStack() as cleanup:
        try:
            require(sha256(server.read_bytes()).hexdigest()==DIGEST)
            phone.check_game()
            scid = f"{secrets.randbelow(2**31):08x}"
            remote = "/data/local/tmp/drapo-"+scid+".jar"
            base = [phone.bin,"-s",phone.name]
            cleanup.callback(phone.cmd,"shell","rm","-f",remote)
            phone.cmd("push",str(server),remote)
        except Exception:
            if video:
                raise VideoClosedError from None
            raise
        local = phone.cmd("forward","tcp:0","localabstract:scrcpy_"+scid).strip().decode()
        if video:
            require(local.isascii() and local.isdigit() and 0 < int(local) <= 65535)
        cleanup.callback(subprocess.run,[*base,"forward","--remove","tcp:"+local],
                         capture_output=True,timeout=6,env=child_env(),check=video)
        try:
            proc = subprocess.Popen([*base,"shell","CLASSPATH="+remote,"app_process","/",
                "com.genymobile.scrcpy.Server","3.3.3","scid="+scid,"tunnel_forward=true",
                *mode,"audio=false","clipboard_autosync=false",
                "send_device_meta=false","send_dummy_byte=true","power_on=false","cleanup=false"],
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=child_env())
            cleanup.callback(_stop,proc,video)
            channel = cleanup.enter_context(_socket(proc,local,video))
        except Exception:
            if video:
                raise VideoClosedError from None
            raise
        yield channel
    if video and proc.returncode:
        raise VideoClosedError
