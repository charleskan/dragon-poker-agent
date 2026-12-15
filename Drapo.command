#!/bin/zsh
set -eu
cd "${0:A:h}"
umask 077
.venv/bin/python -m scripts.build_desktop
exec /usr/bin/open "$PWD/Drapo.app"
