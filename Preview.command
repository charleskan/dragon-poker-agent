#!/bin/zsh
set -eu
cd "${0:A:h}"
print 'Dragon Poker · 離線出牌示範'
print '場上 5、6、8。手牌 3、7、10、K。'
.venv/bin/python -m drapo plan '5 6 8' '3 7 10 K'
print '第一個選項是模型建議。可拖放一段遊戲錄影或截圖到本視窗，再按 Return。直接按 Return 就完成。'
read -r input
if [[ -n "$input" ]]; then
  .venv/bin/python -m drapo replay "${(Q)input}" --skills
fi
