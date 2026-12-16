"""One-way scrcpy 3.3.3 clipboard via a short-lived local ADB forward."""
from contextlib import contextmanager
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
    server = server or SERVER
    require(sha256(server.read_bytes()).hexdigest()==DIGEST)
    phone.check_game()
    scid = f"{secrets.randbelow(2**31):08x}"
    remote = "/data/local/tmp/drapo-"+scid+".jar"
    base = [phone.bin,"-s",phone.name]
    proc = None
    local = None
    try:
        phone.cmd("push",str(server),remote)
        local = phone.cmd("forward","tcp:0","localabstract:scrcpy_"+scid).strip().decode()
        proc = subprocess.Popen([*base,"shell","CLASSPATH="+remote,"app_process","/",
            "com.genymobile.scrcpy.Server","3.3.3","scid="+scid,"tunnel_forward=true",
            "video=false","audio=false","control=true","clipboard_autosync=false",
            "send_device_meta=false","send_dummy_byte=true","power_on=false","cleanup=false"],
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=child_env())
        for _ in range(18):
            time.sleep(.45)
            require(proc.poll() is None)
            with socket.create_connection(("127.0.0.1",int(local)),timeout=6) as channel:
                if channel.recv(1)==b"\x00":
                    yield Paste(channel)
                    return
        raise TimeoutError
    finally:
        if proc:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=3)
        if local:
            subprocess.run([*base,"forward","--remove","tcp:"+local],capture_output=True,timeout=6,env=child_env())
        phone.cmd("shell","rm","-f",remote)
