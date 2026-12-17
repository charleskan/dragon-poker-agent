"""Worker-only VMOS backup operations for the pinned master phone."""
from hashlib import sha256
import json
import os
import re
import time

from .vmos import InventoryError, device_key, require


def _text(value):
    require(isinstance(value, str) and value and value.strip() == value)
    return value


def valid_version(name, code):
    """Only expose a numeric game release label and a positive Android version code."""
    return (isinstance(name, str) and re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,3}", name) is not None
            and type(code) is int and 0 < code <= 2_147_483_647)


def game_version(client, pad):
    """Read a completed DP install from exactly the requested phone, never another row."""
    from drapo.device import PACKAGE

    result = MasterProvider(client)._post("listInstalledApp", {"padCodes": [_text(pad)]})
    require(isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict))
    row = result[0]
    require(row.get("padCode") == pad and isinstance(row.get("apps"), list))
    games = [app for app in row["apps"] if isinstance(app, dict) and app.get("packageName") == PACKAGE]
    require(len(games) == 1)
    game = games[0]
    require(type(game.get("appState")) is int and game["appState"] == 0)
    name, code = game.get("versionName"), game.get("versionCode")
    if isinstance(code, str) and re.fullmatch("[1-9][0-9]{0,9}", code):
        code = int(code)
    require(valid_version(name, code))
    return name, code


def source_fingerprint(row):
    """A renewal changes the rental key but not the identity of the master."""
    require(isinstance(row, dict))
    parts = [row.get(k) for k in ("userId", "padCode", "equipmentId")]
    require(all(type(part) in (int, str) and part for part in parts))
    payload = json.dumps(list(map(str, parts)), separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


class MasterProvider:
    def __init__(self, client):
        require(os.getenv("DRAPO_COMPONENT") == "worker")
        self.client = client

    def _post(self, name, body):
        require(os.getenv("DRAPO_COMPONENT") == "worker")
        require(name in ("userPadList", "listInstalledApp", "backupCalculate", "queryBackupCalculateResult", "addBackup",
                         "queryBackupBatch", "listPadBackups", "listPadBackupIds", "deleteUploadFiles"))
        payload = json.dumps(body, separators=(",", ":"))
        return self.client._request(name, "POST", payload)

    def source(self, fingerprint: str) -> str:
        from .imports import occupied

        rows = self._post("userPadList", {})
        require(isinstance(rows, list))
        matches = [r for r in rows if source_fingerprint(r) == fingerprint]
        require(len(matches) == 1)
        row = matches[0]
        pad = _text(row["padCode"])
        require(sum(r["padCode"] == pad for r in rows) == 1)
        require(sum(str(r["equipmentId"]) == str(row["equipmentId"]) for r in rows) == 1)
        require(row.get("countryCode") == "HK" and row.get("androidVersion") == "13"
                and row.get("configId") == 4 and row.get("configName") == "V08"
                and type(row.get("status")) is int and row["status"] == 1
                and row.get("shareStatus") == "not_sharing" and row.get("authorizeStatus") == "unauthorized"
                and row.get("isTrialEquipment") is False and row.get("monthTransferSwitch") is False
                and type(row.get("createTime")) is int and type(row.get("signExpirationTime")) is int
                and row["createTime"] <= time.time() * 1000 < row["signExpirationTime"])
        key = device_key(row)
        require(isinstance(getattr(self.client, "imports", None), set)
                and key not in self.client.imports and key not in occupied())
        return pad

    def calculate(self, pad, stop) -> int:
        """Return the estimate in bytes. A failed calculation never buys storage."""
        require(not stop.is_set())
        body = {"padCode": _text(pad)}
        task = self._post("backupCalculate", body)
        require(isinstance(task, dict) and task.get("padCode") == pad and task.get("taskId"))
        for _ in range(60):
            require(not stop.is_set())
            result = self._post("queryBackupCalculateResult", body)
            require(isinstance(result, dict) and result.get("padCode") == pad)
            if result.get("status") == "ready":
                size = result.get("totalSize")
                require(type(size) is int and size > 0 and not stop.is_set())
                return size
            require(result.get("status") == "calculating" and not stop.wait(3))
        raise InventoryError("VMOS backup size calculation timed out")

    def create(self, pad, name) -> str:
        result = self._post("addBackup", {"vcPadBackupList": [{"padCode": _text(pad), "name": _text(name)}]})
        require(isinstance(result, dict) and type(result.get("padCount")) is int and result["padCount"] == 1)
        return _text(result.get("batchId"))

    def available(self) -> list[str]:
        ids = self._post("listPadBackupIds", {})
        require(isinstance(ids, list) and len({_text(key) for key in ids}) == len(ids))
        return ids

    def verify(self, pad, name, batch, stop) -> str:
        """Require the exact source and backup ID in both the completed batch and inventory."""
        _text(pad)
        _text(name)
        _text(batch)
        for _ in range(120):
            require(not stop.is_set())
            result = self._post("queryBackupBatch", {"batchId": batch})
            require(isinstance(result, dict) and result.get("batchId") == batch)
            require(all(type(result.get(k)) is int for k in ("deviceCount", "successCount", "failCount", "taskStatus")))
            require(result["deviceCount"] == 1 and result["failCount"] == 0)
            items = result.get("items")
            require(isinstance(items, list) and len(items) == 1)
            item = items[0]
            require(isinstance(item, dict) and item.get("padCode") == pad and type(item.get("status")) is int)
            if result["taskStatus"] == 2:
                require(result["successCount"] == 1 and item["status"] == 2)
                key = _text(item.get("backupId"))
                require(not stop.is_set())
                records = self._post("listPadBackups", {"name": name})
                require(isinstance(records, list) and len(records) == 1 and isinstance(records[0], dict)
                        and records[0].get("name") == name and records[0].get("backupId") == key)
                require(not stop.is_set())
                require(key in self.available() and not stop.is_set())
                return key
            require(result["taskStatus"] in (0, 1) and item["status"] in (0, 1, 2) and not stop.wait(5))
        raise InventoryError("VMOS backup verification timed out")

    def delete(self, backup_id):
        # VMOS signs and accepts a bare JSON array, even for a single backup.
        result = self._post("deleteUploadFiles", [_text(backup_id)])
        require(isinstance(result, dict) and type(result.get("deletedCount")) is int
                and result["deletedCount"] == 1 and result.get("failed") == [])
