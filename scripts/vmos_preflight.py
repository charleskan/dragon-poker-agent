"""Run as python -m scripts.vmos_preflight. No account access without --live."""
import argparse
import json
import os
from pathlib import Path
import stat
import sys

import cv2

from drapo.adb_runtime import SUPPORTED_SIZES
from portal.vmos import Inventory, InventoryError


def load_keys(path):
    if path is None:
        return os.getenv("VMOS_ACCESS_KEY"), os.getenv("VMOS_SECRET_KEY")
    if os.environ.get("DRAPO_COMPONENT"):
        raise InventoryError("Local key files are operator-only")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 4096):
            raise InventoryError("Expected a private operator-owned credentials file")
        values = {}
        for line in stream:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if key not in ("VMOS_ACCESS_KEY", "VMOS_SECRET_KEY") or not sep or key in values:
                raise InventoryError("Invalid credentials file")
            values[key] = value.strip()
    return values.get("VMOS_ACCESS_KEY"), values.get("VMOS_SECRET_KEY")


def check(frame, inventory=None, backup=None):
    image = cv2.imread(str(frame))
    if image is None:
        raise InventoryError("Unreadable reference screenshot")
    size = image.shape[1], image.shape[0]
    blockers = []
    report = {"reference_size": size, "blockers": blockers}
    if size not in SUPPORTED_SIZES:
        blockers.append("unsupported_adb_geometry")
    if inventory is not None:
        inventory.verify_backup(backup)
        day = inventory.day_offer()
        report.update(backup_available=True, in_stock=day.in_stock,
                      price_us_cents=day.price_cents, balance_us_cents=day.balance_cents,
                      shortfall_us_cents=day.shortfall_cents)
        if not day.in_stock:
            blockers.append("sold_out")
        if day.shortfall_cents:
            blockers.append("insufficient_balance")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frame", required=True, type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--backup")
    args = parser.parse_args()
    if args.live and not args.backup:
        parser.error("--live needs --backup")
    if not args.live and (args.key_file or args.backup):
        parser.error("--key-file and --backup require --live")
    try:
        inventory = Inventory(*load_keys(args.key_file)) if args.live else None
        result = check(args.frame, inventory, args.backup)
    except InventoryError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, AttributeError, KeyError, cv2.error):
        print("Invalid local input or unexpected VMOSCloud response", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 2 if result["blockers"] else 0


if __name__ == "__main__":
    sys.exit(main())
