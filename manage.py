#!/usr/bin/env python3
import os
import sys
from pathlib import Path
import tempfile

if __name__ == "__main__":
    os.umask(0o077)
    os.chdir(Path(__file__).resolve().parent)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "portal.settings")
    if sys.argv[1:2] == ["test"]:
        scratch = tempfile.TemporaryDirectory()
        os.environ["DRAPO_WEB_STATE"] = scratch.name
        os.environ["DRAPO_TESTING"] = "1"
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)
