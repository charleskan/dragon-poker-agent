"""Replay accounts, activities, SP and hands locally. No model or handset required."""

import argparse
import asyncio
import os
from pathlib import Path
import sys
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "portal.settings")

from scripts.check_sp_turns import main as turns
from scripts.check_quest_stream import replay


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--streams", type=Path, help="Optional local directory holding pve-sample-3/4.png"
    )
    cli = parser.parse_args()
    import django

    django.setup()
    from scripts.check_login import check

    with patch("portal.recovery._ask", side_effect=AssertionError("Unexpected remote inference")) as ask:
        check()
        asyncio.run(turns())
        asyncio.run(replay())
        if cli.streams:
            from scripts.check_four_streams import main as four

            asyncio.run(four(cli.streams))
        ask.assert_not_called()
    assert not {"portal.engine", "drapo.system_one"}.intersection(sys.modules)
    print("Local screen routing, SP and menu replays passed. No D1 or Codex calls.")


if __name__ == "__main__":
    main()
