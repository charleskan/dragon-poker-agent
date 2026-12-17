"""Read-only VMOSCloud inventory for the operator and the cloud worker."""
import hashlib
import json
import os
import time
from dataclasses import dataclass

import requests


class InventoryError(RuntimeError):
    pass


def require(value):
    if not value:
        raise InventoryError("VMOSCloud verification failed")


def device_key(row):
    """Stable for one rental only. Never include account or pad IDs in dashboard data."""
    values = [row[k] for k in ("userId", "padCode", "equipmentId", "createTime", "signExpirationTime")]
    require(all(values))
    return "vmos-" + hashlib.sha256(json.dumps(list(map(str, values))).encode()).hexdigest()


def _one(items, description):
    matches = list(items)
    if len(matches) != 1:
        raise InventoryError(f"Expected one {description}, found {len(matches)}")
    return matches[0]


def _cents(value):
    if type(value) is not int or value < 0:
        raise InventoryError("Invalid USD cents")
    return value


@dataclass(frozen=True)
class DayOffer:
    sku: int
    price_cents: int
    balance_cents: int
    in_stock: bool

    @property
    def shortfall_cents(self):
        return max(0, self.price_cents - self.balance_cents)


class Inventory:
    """No purchase, power, clone, shell-command or deletion endpoint is allowed."""

    _queries = {
        "getCloudGoodList": ("GET", "androidVersion=13"),
        "getAccountBalance": ("GET", ""),
        "listPadBackups": ("POST", "{}"),
        "listPadBackupIds": ("POST", "{}"),
    }

    def __init__(self, access, secret):
        if os.environ.get("DRAPO_COMPONENT", "") not in ("", "worker"):
            raise InventoryError("Only the operator or worker may inspect VMOSCloud")
        if not access or not secret:
            raise InventoryError("Missing VMOSCloud credentials")
        self._access = access
        self._secret = secret

    def _query(self, name):
        return self._request(name, *self._queries[name])

    def _request(self, name, method, payload):
        path = "/vcpcloud/api/padApi/" + name
        timestamp = str(int(time.time()))
        signature = hashlib.sha256(
            (self._secret + timestamp + path + payload).encode()
        ).hexdigest()
        url = "https://api.vmoscloud.com" + path
        if method == "GET" and payload:
            url += "?" + payload
        headers = {"X-Access-Key": self._access, "X-Timestamp": timestamp,
                   "X-Sign": signature, "Content-Type": "application/json"}
        try:
            response = requests.request(
                method, url, headers=headers, data=payload if method == "POST" else None,
                timeout=(5, 15), allow_redirects=False,
            )
            if response.status_code != 200:
                raise InventoryError(f"{name} HTTP {response.status_code}")
            result = response.json()
        except (requests.RequestException, ValueError):
            raise InventoryError(f"{name} connection or JSON failure") from None
        if not isinstance(result, dict) or result.get("code") != 200 or "data" not in result:
            raise InventoryError(f"{name} failed")
        return result["data"]

    def verify_backup(self, name=None, *, backup_id=None):
        """Resolve an explicit name or a receipt ID against the cloneable inventory."""
        require((name is None) != (backup_id is None))
        entries = self._query("listPadBackups")
        available = self._query("listPadBackupIds")
        if (not isinstance(entries, list) or not isinstance(available, list)
                or not all(isinstance(x, dict) for x in entries)):
            raise InventoryError("Invalid backup inventory")
        if backup_id is not None:
            require(isinstance(backup_id, str) and backup_id.strip())
            match = _one((x for x in entries if x.get("backupId") == backup_id), "backup by ID")
            name = match.get("name")
        require(isinstance(name, str) and name.strip())
        record = _one((x for x in entries if x.get("name") == name), "named backup")
        key = record.get("backupId")
        if (not isinstance(key, str) or not key.strip() or available.count(key) != 1
                or sum(x.get("backupId") == key for x in entries) != 1):
            raise InventoryError("Backup not available for cloning")

        return key

    def day_offer(self):
        """One Hong Kong Android 13 V08 for 24h, priced for this account."""
        return self.quote(1)

    def quote(self, days):
        require(type(days) is int and days in (1, 30))
        models = self._query("getCloudGoodList")["configs"]
        model = _one((m for m in models if m["configName"] == "V08"), "V08")
        require(model.get("configId", 4) == 4)
        region = _one((r for r in model["countryList"] if r["armCountryCode"] == "HK"), "HK region")
        plan = _one((s for s in model["goodTimes"] if s["goodTime"] == days * 1440
                     and s["equipmentNumber"] == 1 and s["chargeType"] == 1), "V08 SKU")
        if type(plan["id"]) is not int or plan["id"] <= 0 or type(region["sellOutFlag"]) is not bool:
            raise InventoryError("Invalid SKU or stock")
        return DayOffer(plan["id"], _cents(plan["goodPrice"]),
                        _cents(self._query("getAccountBalance")["accountBalance"]),
                        not region["sellOutFlag"])
