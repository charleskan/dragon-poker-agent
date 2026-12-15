#!/bin/zsh
set -eu
cd "${0:A:h}"
umask 077
if [[ ! -x Drapo.app/Contents/MacOS/ReadText ]]; then
  .venv/bin/python -m scripts.build_desktop
fi
exec .venv/bin/python -m portal.launch
