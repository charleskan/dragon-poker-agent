"""Fingerprint the deployed worker files, independently of the web revision."""
from functools import cache
from hashlib import sha256
from pathlib import Path


@cache
def worker_version():
    root = Path(__file__).resolve().parent.parent
    files = [p for folder in ("drapo", "portal") for p in (root / folder).glob("*.py")
             if not p.name.startswith("test") and p.name != "qa_settings.py"]
    files.extend(root / name for name in (
        "scripts/farm.py", "scripts/dashboard.py", "scripts/play_session.py", "scripts/google_play.py",
        "scripts/vmos_android.py", "scripts/vmos_clipboard.py",
        "model/pve.npz", "model/skills.npz", "model/vmos_labels.json",
    ))
    digest = sha256()
    for path in sorted(files):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()
