#!/bin/zsh
set -eu
cd "${0:A:h}"
umask 077
exec .venv/bin/python -m portal.launch --stop
