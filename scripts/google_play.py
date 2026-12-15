"""Local macOS launcher. No login values cross the browser or command line."""

from pathlib import Path
import fcntl
import os
import subprocess
import sys
from tempfile import TemporaryDirectory

BASE = Path(__file__).resolve().parents[1]
SOURCE = BASE / "scripts/PlayAccount.swift"
CACHE = BASE / "private/google-play"
HELPER = CACHE / "DrapoPlay.dylib"
LOCKFILE = CACHE / "settings.lock"


def window_open():
    """Report a settings dialog opened from Finder or a previous server."""
    try:
        if LOCKFILE.is_symlink() or not LOCKFILE.is_file():
            return False
        with LOCKFILE.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def build(*, test_only=False):
    if sys.platform != "darwin":
        raise RuntimeError("macOS Keychain is required")
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if CACHE.is_symlink() or CACHE.stat().st_uid != os.getuid() or CACHE.stat().st_mode & 0o077:
        raise RuntimeError("Invalid local build directory")
    if not test_only and HELPER.is_file() and HELPER.stat().st_mtime_ns >= SOURCE.stat().st_mtime_ns:
        return
    with TemporaryDirectory(dir=CACHE) as tmp:
        output = Path(tmp) / HELPER.name
        command = [
            "/usr/bin/swiftc",
            "-O",
            "-module-cache-path",
            str(CACHE / "swift-cache"),
            "-emit-library",
            "-module-name",
            "DrapoPlay",
        ]
        if test_only:
            command.extend(["-D", "PLAY_VAULT_TEST"])
        subprocess.run([*command, str(SOURCE), "-o", str(output)], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", output], check=True)
        if test_only:
            from ctypes import CDLL

            result = CDLL(str(output)).drapo_ephemeral_keychain_test()
            if result:
                raise SystemExit(f"Keychain test failed ({result})")
            print("Temporary Keychain entry created, updated, verified and removed.")
        else:
            output.chmod(0o700)
            output.replace(HELPER)


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["--build"]:
        build()
        return
    if sys.argv[1:] == ["--test-vault"]:
        build(test_only=True)
        return
    if sys.argv[1:]:
        raise SystemExit("No credentials or arguments are accepted.")
    build()
    with LOCKFILE.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("請查看已開啟的 Google Play 設定視窗。") from None
        from ctypes import CDLL

        result = CDLL(str(HELPER)).drapo_play_configure()
        if result < 0:
            raise SystemExit("未能更新 Google Play 設定。")


if __name__ == "__main__":
    main()
