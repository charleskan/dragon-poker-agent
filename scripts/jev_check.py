"""Try one Jev decision on a reviewed, non-sensitive game image. No phone or ADB access."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import stat

import cv2 as cv

from drapo.jev import JevClient, JevError
from drapo.jev_prompts import questions


def local_key(path):
    if not path:
        return os.getenv("OPENROUTER_API_KEY", "")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 65536):
            raise JevError("Expected an operator-owned private .env (0600)")
        keys = [line.strip().split("=", 1)[1].strip().strip("\"'") for line in stream
                if line.strip().startswith("OPENROUTER_API_KEY=")]
    if len(keys) != 1:
        raise JevError("Expected one OPENROUTER_API_KEY in the selected file")
    return keys[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--env-file", type=Path, help="Read only OPENROUTER_API_KEY")
    parser.add_argument("--send", action="store_true", required=True,
                        help="Send this reviewed image to OpenRouter. Never submit login or private data.")
    parser.add_argument("phase", choices=("home", "everyone", "areas", "stage", "confirm", "battle", "results", "return"))
    parser.add_argument("image", type=Path)
    args = parser.parse_args()
    if os.getenv("DRAPO_COMPONENT"):
        parser.error("Local use only")
    try:
        image = cv.imread(str(args.image))
        if image is None:
            parser.error("Unreadable image")
        client = JevClient(local_key(args.env_file), timeout=10)
        try:
            result = client.decide(image, **questions(args.phase))
            print(json.dumps(asdict(result)))
        finally:
            client.close()
    except JevError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, UnicodeError):
        raise SystemExit("Cannot read local file") from None


if __name__ == "__main__":
    main()
