#!/bin/zsh
set -eu
cd "$(dirname "$0")"
umask 077
exec .venv/bin/python -m scripts.google_play
