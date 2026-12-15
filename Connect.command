#!/bin/zsh
set -eu
cd "${0:A:h}"
umask 077
print 'Dragon Poker · 連接 Clousd'
print '請在瀏覽器登入，然後前往 Settings → Connections → API keys。'
print '先用 read 權限即可列出手機。操作手機時需要該手機的 control 權限。'
print '金鑰只在此機輸入，存於 private/clousd.key。這一步不會建立或開啟手機。'
open 'https://clousd.com/login/'
.venv/bin/python -m drapo connect
