"""Assemble the owner's single-file Cloud Shell upload, with no credentials or state."""
from pathlib import Path
import os
import sys
from tempfile import NamedTemporaryFile


def source():
    root = Path(__file__).resolve().parent
    owner = (root / "owner.py").read_text(encoding="utf-8")
    script = (root / "bootstrap.sh").read_text(encoding="utf-8")
    if owner.count("BOOTSTRAP = None") != 1:
        raise ValueError("Missing setup marker")
    combined = owner.replace("BOOTSTRAP = None", f"BOOTSTRAP = {script!r}")
    compile(combined, "drapo-setup.py", "exec")
    return combined


def write(target):
    content = source()
    with NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False) as out:
        out.write(content)
    os.replace(out.name, target)
    if target.read_text(encoding="utf-8") != content:
        raise ValueError("Upload verification failed")
    return target


def console(target):
    entry = Path(__file__).with_name("console.py").read_text(encoding="utf-8")
    compile(entry, "drapo-console.command", "exec")
    with NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False) as out:
        out.write(entry)
    os.chmod(out.name, 0o700)
    os.replace(out.name, target)
    return target


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home() / "Downloads" / "drapo-setup.py"
    print(write(target))
    print(console(target.with_name("drapo-console.command")))
