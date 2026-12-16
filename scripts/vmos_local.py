"""Build and run the one-off Docker Console on this Mac. Default is offline."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--proof", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--build", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if args.resume and not args.live:
        parser.error("Resume requires live mode")
    port = 18739 if args.live else 18738
    name = "drapo-vmos-live" if args.live else "drapo-vmos-test"
    image = "drapo-cloud:vmos-e2e"
    if args.build:
        for recipe, tag in (("cloud", "drapo-cloud:vmos-base"), ("vmos", image)):
            run("docker", "build", "--platform", "linux/amd64", "--build-arg",
                f"TRIAL_UID={os.getuid()}", "-f", "Dockerfile."+recipe, "-t", tag, ".")
    extra = []
    if args.live:
        if not args.proof:
            parser.error("--proof needs the operator's master reference directory")
        state = Path("private/vmos-e2e").resolve()
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (state/"order.lock").exists() != args.resume:
            raise SystemExit("Order already attempted. No automated retry.")
        for filename in ("v08pad", "v08finalbatch"):
            (state/filename).write_text((args.proof/filename).read_text().strip())
        import cv2
        title = cv2.imread("../dragon-poker-agent/private/vmos-proof-20261216/daily-title.jpg")
        if title is None or title.shape[:2] != (1280,720):
            raise ValueError("Missing approved reference")
        if not cv2.imwrite(str(state/"title-button.png"), title[1132:1177,443:699]):
            raise OSError("No title reference")
        keyfile = Path.home()/".config/dragon-poker-agent/vmos.env"
        extra = ["-v", f"{state}:/trial", "-v", f"{keyfile}:/run/vmos.env:ro"]
    if args.resume:
        extra.extend(["-e","DRAPO_VM_RESUME=1"])
    run("docker", "run", "-d", "--rm", "--platform", "linux/amd64", "--name", name,
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
        "-p", f"127.0.0.1:{port}:{port}", *extra, image, *(["--live"] if args.live else []),
        stdout=subprocess.DEVNULL)
    opened = False
    try:
        for _ in range(90):
            logs = run("docker","logs",name,capture_output=True).stdout
            if b"Console ready" in logs:
                break
            time.sleep(1)
        else:
            raise TimeoutError("Server not ready")
        bootstrap = ("import django;django.setup();from portal.initialize import local_start;"
                     "print(local_start())")
        base = f"http://127.0.0.1:{port}"
        url = run("docker","exec","-e","DJANGO_SETTINGS_MODULE=portal.settings","-e",
                  "DRAPO_ORIGIN="+base,name,"python","-c",bootstrap,
                  text=True,capture_output=True).stdout.strip()
        if not url.startswith(base+"/#setup="):
            raise RuntimeError("Local login unavailable")
        if args.live:
            # Pass the single-use URL over stdin, never into logs or process arguments.
            run("osascript", "-",
                input='tell application "Safari"\nmake new document with properties {URL:'+
                      json.dumps(url)+'}\nactivate\nend tell', text=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            opened = True
            print("已開啟",base)
        else:
            run("node","scripts/vmos_console_test.cjs",input=url,text=True,timeout=60)
    finally:
        if not opened:
            run("docker","stop",name,stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
