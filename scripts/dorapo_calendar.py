from contextlib import contextmanager, redirect_stdout
import json
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
from types import SimpleNamespace
from uuid import UUID

from scripts.calendar_frame import bright_control, classify
from scripts.vmos_android import connect


@contextmanager
def _operator_io():
    previous = os.environ.get("PATH")
    sdk = Path.home() / "Library/Android/sdk/platform-tools"
    add = not shutil.which("adb") and os.access(sdk / "adb", os.X_OK)
    if add:
        os.environ["PATH"] = str(sdk) + os.pathsep + (previous or os.defpath)
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink):
            yield
    finally:
        if add:
            if previous is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = previous


def _keyboard_hidden(phone):
    shown = re.findall(rb"\bmInputShown=(\S+)", phone.cmd("shell", "dumpsys", "input_method"))
    return bool(shown) and all(v == b"false" for v in shown)


def _observe(phone, nonce, read):
    prior = None
    for attempt in range(18):
        if attempt and prior is None:
            time.sleep(.42)
        if not _keyboard_hidden(phone):
            return None
        stamp = int(time.time())
        image = phone.observe().image
        if not bright_control(image, read):
            prior = None
            continue
        if prior is None:
            prior = image, stamp
            continue
        first, observed = prior
        a = classify(first, nonce, read)
        b = classify(image, nonce, read)
        if not a or not b or a[1] is not True or b[1] is not True or a[0] != b[0]:
            return None
        if not re.fullmatch("[0-9a-f]{64}", a[0]):
            return None
        return a[0], observed
    return None


def _read_original(job, call, tools, directory, observe, *, after_bonus=False):
    def scope():
        if not after_bonus:
            details = call("get_test_scope", calendar_job_id=job)
            return {"device_proof": details["calendar_device_proof"]}, ()
        from portal.vmos_panels import LOGIN_PROMPTS

        details = call("get_test_scope", login_job_id=job)
        sent = details["login_prompts"]
        if (type(sent) is not list or "bonus" not in sent or len(sent) != len(set(sent))
                or any(k not in LOGIN_PROMPTS for k in sent)):
            raise ValueError
        return {"device_proof": details["login_device_proof"]}, tuple(sent)

    initial, prompts = scope()
    inventory = tools.Inventory(*tools.load_keys(directory / "vmos.env"))

    def post(method, **params):
        return inventory._request(method, "POST", json.dumps(params, separators=(",", ":")))

    def select(proof):
        rows = post("userPadList")
        row, = [r for r in rows if tools._matches_proof(proof, tools.device_key(r))]
        pad = row["padCode"]
        if not pad or sum(r["padCode"] == pad for r in rows) != 1:
            raise ValueError
        return pad, tools.device_key(row)

    pad, device = select(initial)

    def ready():
        if select(initial) != (pad, device):
            raise ValueError

    trial = SimpleNamespace(pad=pad, ready=ready, post=post, stop=threading.Event(), adb_closed=False)
    with _operator_io(), connect(trial, lambda _: None, preserve_geometry=True, production=True) as phone:
        result = observe(phone)
    latest, recorded = scope()
    if trial.adb_closed is not True or prompts != recorded or select(latest) != (pad, device):
        raise ValueError
    return result, prompts


def login_status(job_id: UUID, *, call, tools, directory):
    from scripts.login_frame import LOGIN_FLAGS, inspect_login

    if not isinstance(job_id, UUID):
        return {"error": "invalid_job"}

    def observe(phone):
        samples = []
        for _ in range(2):
            if not _keyboard_hidden(phone):
                raise ValueError
            at = int(time.time())
            flags = inspect_login(phone.observe().image, tools.read)
            if (not isinstance(flags, dict) or not flags or not flags.keys() <= LOGIN_FLAGS
                    or any(type(value) is not bool for value in flags.values())):
                raise ValueError
            samples.append((at, {key for key, value in flags.items() if value}))
        return samples

    try:
        pair, prompts = _read_original(str(job_id), call, tools, directory, observe, after_bonus=True)
        (start, first), (end, second) = pair
        return dict(observed_at=[start, end], recorded_steps=list(prompts), read_only=True, adb_closed=True,
                    both=sorted(first & second), first_only=sorted(first-second), second_only=sorted(second-first))
    except Exception:
        return {"error": "login_observation_unavailable"}


def _confirm(job, nonce, call, tools, directory):
    pair, _ = _read_original(job, call, tools, directory, lambda phone: _observe(phone, nonce, tools.read))
    if pair is None:
        return None
    proof, observed = pair
    if not 0 <= time.time() - observed < 95:
        return None
    return dict(job_id=job, calendar_proof=proof, observed_at=observed)


def _receipt(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > 512):
            raise ValueError
        data = json.load(f)
        if (data.keys() != {"job_id", "calendar_proof", "observed_at"}
                or not re.fullmatch("[0-9a-f]{64}", data["calendar_proof"])
                or type(data["observed_at"]) is not int or not 1 <= data["observed_at"] < 2**63):
            raise ValueError
        return data


def confirm_calendar(job_id: UUID, nonce: UUID, *, call, tools, directory):
    if not isinstance(job_id, UUID) or not isinstance(nonce, UUID):
        return {"error": "invalid_calendar_check"}
    path = directory / f"calendar-{nonce.hex}.json"
    try:
        data = _receipt(path)
        if data is None:
            data = _confirm(str(job_id), str(nonce), call, tools, directory)
            if data is None:
                return {"error": "calendar_unconfirmed"}
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
        elif data["job_id"] != str(job_id):
            return {"error": "calendar_nonce_conflict"}
    except Exception:
        return {"error": "calendar_unavailable"}
    try:
        reply = call("resume_test_login", nonce=str(nonce), **data)
        key = UUID(reply["job_id"])
        if (key not in (job_id, nonce) and reply["action"] == "sync" and reply["resume_login"] is True
                and type(reply["active"]) is bool
                and reply["result"] in ("pending", "running", "success", "stopped", "incomplete", "error")):
            return dict(job_id=str(key), action="sync", resume_login=True, active=reply["active"], result=reply["result"])
    except Exception:
        pass
    return {"error": "calendar_submit_unconfirmed"}
