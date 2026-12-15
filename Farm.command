#!/bin/zsh
set -eu
cd "${0:A:h}"
umask 077
exec /usr/bin/caffeinate -is .venv/bin/python -u -m scripts.farm "$@"
