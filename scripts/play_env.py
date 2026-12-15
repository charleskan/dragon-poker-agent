"""Local test configuration. Never export the values, source the file or print them."""

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import warnings


ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / ".env"
KEYS = ("CLOUSD_API_KEY", "GOOGLE_PLAY_EMAIL", "GOOGLE_PLAY_PASSWORD")
EMPTY = "".join(f"{key}=\n" for key in KEYS)
MAX_BYTES = 65536


class ConfigurationError(ValueError):
    pass


def read_file(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ConfigurationError
        raw = file.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ConfigurationError
        return raw.decode("utf-8")


def validate(record):
    if set(record) != set(KEYS):
        raise ConfigurationError
    key, email, password = (record[k] for k in KEYS)
    if (
        not all(isinstance(v, str) and v and v.isprintable() for v in (key, email, password))
        or not re.fullmatch(r"[!-~]{1,4096}", key)
        or len(email) > 254
        or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
        or len(password) > 1024
    ):
        raise ConfigurationError
    return record


def parse(text):
    """Load three literal values. No shell, interpolation or environment fallbacks."""
    found = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if name not in KEYS:
            continue
        if not sep or name in found:
            raise ConfigurationError
        value = value.strip()
        if value.startswith('"'):
            value = json.loads(value)
        elif value.startswith("'"):
            if len(value) < 2 or not value.endswith("'"):
                raise ConfigurationError
            value = value[1:-1]
        found[name] = value
    return validate(found)


def load(path=FILE):
    try:
        return parse(read_file(path))
    except (ValueError, OSError, RecursionError):
        raise ConfigurationError("請核對本機 .env 的三個設定、檔案擁有者及 0600 權限。") from None


def configure(path=FILE):
    # An existing user-managed file is never replaced by this helper.
    try:
        before = read_file(path)
    except FileNotFoundError:
        before = None
    if before not in (None, "", EMPTY):
        load(path)
        print("本機 .env 已有三項設定，保留原值。")
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ConfigurationError
    print("Drapo 本機 Google Play 設定")
    print("只會在專案根目錄 .env 儲存明文，權限 0600。請勿分享或上載此檔案。")
    print("這一步不會連線、開機、登入或部署。請使用專用 Google 帳號，不要輸入遊戲引繼資料。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        record = dict(
            zip(
                KEYS,
                (
                    getpass.getpass("Clousd API key（隱藏輸入）：").strip(),
                    getpass.getpass("Google Play 電郵（隱藏輸入）：").strip(),
                    getpass.getpass("Google Play 密碼（隱藏輸入）："),
                ),
            )
        )
        if record[KEYS[2]] != getpass.getpass("再次輸入 Google Play 密碼（隱藏輸入）："):
            raise ConfigurationError
    validate(record)
    data = "".join(f"{key}={json.dumps(record[key], ensure_ascii=False)}\n" for key in KEYS)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".env.", mode="w", encoding="utf-8", delete=False
    ) as f:
        temp = Path(f.name)
        try:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if before is None:
                os.link(temp, path)
            else:
                if read_file(path) != before:
                    raise ConfigurationError
                os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    load(path)
    print("三項設定已寫入本機 .env，已核對檔案權限和格式。未測試登入。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configure", action="store_true")
    args = parser.parse_args()
    try:
        if args.configure:
            configure()
        else:
            load()
            print("本機 .env 三項設定及權限已核對，未連線。")
    except (Exception, KeyboardInterrupt):
        raise SystemExit("設定未完成。請核對 .env 權限、電郵格式和兩次密碼。沒有開機。") from None


if __name__ == "__main__":
    main()
