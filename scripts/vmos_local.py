"""Build and run the one-off Docker Console on this Mac. Default is offline."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def resume_mounts(state, source):
    from scripts.vmos_handoff import RECEIPT, receipt
    from scripts.vmos_resume import check_records

    if (state / RECEIPT).exists():
        receipt(state)
    else:
        check_records(state, after_transfer=True)
    return profile_mounts(state, source)


def profile_mounts(state, source):
    from drapo.route import GRASSLAND
    from portal.update import ERROR_SAMPLE, PROGRESS_SAMPLE
    from scripts.vmos_after import SAMPLE, reference
    from scripts.vmos_profile import TEMPLATES

    prompt = state / "check-panel.png"
    if not prompt.is_file():
        prompt = (source / "samples/required-download.png").resolve()
    if prompt.is_symlink():
        raise ValueError("Expected local reference")
    reference(prompt)
    mounts = ["-v", f"{prompt}:{SAMPLE}:ro"]
    for template in (ERROR_SAMPLE, PROGRESS_SAMPLE):
        file = (source.parent / template).resolve()
        if file.is_file():
            mounts.extend(["-v", f"{file}:/app/{template}:ro"])
    for name in (*TEMPLATES, *(f"pve/{key}.npz" for key in sorted(GRASSLAND))):
        file = (source / name).resolve(strict=True)
        if not file.is_relative_to(source.resolve()) or not file.is_file():
            raise ValueError("Missing private grass profile")
        mounts.extend(["-v", f"{file}:/app/private/{name}:ro"])
    return mounts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--proof", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--after-transfer", action="store_true",
                        help="Continue an already transferred game without accepting credentials")
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--arm64", action="store_true", help="Native Apple Silicon trial image")
    args = parser.parse_args()
    os.umask(0o077)
    if args.resume and not args.live:
        parser.error("Resume requires live mode")
    if args.after_transfer and args.proof:
        parser.error("Do not supply a master backup for an already transferred game")
    if args.after_transfer and args.live:
        args.resume = True
    port = 18739 if args.live else 18738
    name = "drapo-vmos-live" if args.live else "drapo-vmos-test"
    platform = "linux/arm64" if args.arm64 else "linux/amd64"
    suffix = "-arm64" if args.arm64 else ""
    image = "drapo-cloud:vmos-e2e" + suffix
    base_image = "drapo-cloud:vmos-base" + suffix
    if args.build:
        run("docker", "build", "--platform", platform, "-f", "Dockerfile.cloud", "-t", base_image, ".")
        run("docker", "build", "--platform", platform, "--build-arg", f"VMOS_BASE={base_image}",
            "--build-arg", f"TRIAL_UID={os.getuid()}", "-f", "Dockerfile.vmos", "-t", image, ".")
    extra = []
    if args.live:
        if not args.after_transfer and not args.proof:
            parser.error("--proof needs the operator's master reference directory")
        keyfile = Path.home()/".config/dragon-poker-agent/vmos.env"
        if (not keyfile.is_file() or keyfile.is_symlink() or keyfile.stat().st_uid != os.getuid()
                or keyfile.stat().st_mode & 0o077):
            raise SystemExit("Missing private VMOS key file or unsafe permissions (expected 0600).")
        state = Path("private/vmos-e2e")
        if state.is_symlink() or (state.exists() and (state.stat().st_mode & 0o077 or
                                                    state.stat().st_uid != os.getuid())):
            raise SystemExit("Expected an operator-owned 0700 trial directory.")
        state = state.resolve()
        if (state/"grass.complete").exists():
            raise SystemExit("已完成一場初始草原，沒有連線或再次出發。")
        if (state/"grass.lock").exists():
            raise SystemExit("已有出發紀錄，請核對結算，不會再次出發。")
        source = Path("../dragon-poker-agent/private")
        key_mount = f"{keyfile}:/run/vmos.env:ro"
        if set(keyfile.parent.iterdir()) == {keyfile}:
            key_mount = f"{keyfile.parent}:/run/drapo-auth:ro"
        extra = ["-v", f"{state}:/trial", "-v", key_mount]
        if args.after_transfer:
            from portal.vmos import InventoryError
            try:
                extra += resume_mounts(state, source)
            except (InventoryError, OSError, ValueError):
                raise SystemExit("Original transfer records or 923 MB reference not verified. No action.") from None
        else:
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
            if (state/"handoff.json").exists():
                raise SystemExit("A cross-Mac handoff only supports --after-transfer.")
            if (state/"submission.lock").exists():
                raise SystemExit("Transfer already submitted. Use --after-transfer only after verifying success.")
            if (state/"order.lock").exists() != args.resume:
                raise SystemExit("Order already attempted. No automated retry.")
            # When the private profile is present, a confirmed transfer can
            # enter the same guarded continuation without a second submission.
            if (state/"check-panel.png").is_file() or (source/"samples/required-download.png").is_file():
                extra += profile_mounts(state, source)
            for filename in ("v08pad", "v08finalbatch"):
                (state/filename).write_text((args.proof/filename).read_text().strip())
            import cv2
            title = cv2.imread(str(source/"vmos-proof-20261216/daily-title.jpg"))
            if title is None or title.shape[:2] != (1280,720):
                raise ValueError("Missing approved reference")
            if not cv2.imwrite(str(state/"title-button.png"), title[1132:1177,443:699]):
                raise OSError("No title reference")
    if args.resume:
        extra.extend(["-e","DRAPO_VM_RESUME=1"])
    flags = ["--after-transfer"] if args.after_transfer else []
    run("docker", "run", "-d", "--rm", "--platform", platform, "--name", name,
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
        "-p", f"127.0.0.1:{port}:{port}", *extra, image, *flags, *(["--live"] if args.live else []),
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
            run("node","scripts/vmos_console_test.cjs",*flags,input=url,text=True,timeout=60)
    finally:
        if not opened:
            run("docker","stop",name,stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
