"""Server-owned, composable SP decisions. No user programs or action coordinates."""

from dataclasses import dataclass
from typing import Callable

from .policy import value
from .tactics import shuffle_targets

SKILL_NAMES = {
    "card_up": "カード化UP2体",
    "fifty": "スキル50%発動",
    "absolute": "スキル絶対発動",
    "shuffle3": "手札シャッフル3",
    "wcombo": "スキル絶対W合体",
}


def double_fusion(board, state, slot):
    """Only use W on a known fusion with two compatible, participating allies."""
    if (
        state.sp_points != 100
        or slot not in board.enabled
        or state.skills[slot - 1] != "fusion"
        or len(state.fusion_targets) < 2
    ):
        return False
    own = board.hand[slot - 1]
    if own in board.field:
        return False
    _, _, active = value(tuple(sorted(board.field + (own,))))
    partners = {rank for rank in state.fusion_targets if board.field.count(rank) == 1 and rank in active}
    return own in active and len(partners) >= 2 and set(state.protected) <= active


@dataclass(frozen=True)
class Rule:
    skill: str
    test: Callable


@dataclass(frozen=True)
class Strategy:
    key: str
    label: str
    description: str
    rules: tuple[Rule, ...]

    def choose(self, board, state, info):
        if (
            not state
            or not state.cpu_only
            or state.sp_used
            or not state.sp_ready
            or board.enabled != (1, 2, 3, 4)
        ):
            return None
        for rule in self.rules:
            if rule.test(board, state, info):
                return rule.skill
        return None

    def disabled(self, items, *, fusion=False):
        if not self.rules:
            return ""
        known = [key for key in items[:4] if key in SKILL_NAMES]
        if len(set(known)) != len(known):
            return "SP 裝備辨識有重複，請重新同步"
        missing = [SKILL_NAMES[r.skill] for r in self.rules if r.skill not in known]
        if missing:
            return "未確認裝備 " + "、".join(missing)
        if len(known) < 2:
            return "需要核對至少兩個 SP 按鈕"
        if not fusion and any(r.skill == "wcombo" for r in self.rules):
            return "缺少 W 合體、合體卡及對象的戰鬥辨識樣本"
        return ""


ABSOLUTE = Rule(
    "absolute",
    lambda b, s, i: bool(i.get("prefer_absolute")) and s.skills[i["pick"]["slot"] - 1] == "attack",
)
SHUFFLE = Rule("shuffle3", lambda b, s, i: bool(shuffle_targets(b, s)))
DOUBLE = Rule("wcombo", lambda b, s, i: double_fusion(b, s, i["pick"]["slot"]))

STRATEGIES = {
    s.key: s
    for s in (
        Strategy("off", "只出牌", "不使用 SP。", ()),
        Strategy("absolute", "絶発", "當攻擊卡有機會參與牌型時，發動指定技能。", (ABSOLUTE,)),
        Strategy("both", "絶発 ＋ 洗牌 3", "優先絶発，後手缺順子關鍵牌時才洗牌。", (ABSOLUTE, SHUFFLE)),
        Strategy("wcombo", "W 合體", "100 SP，合體卡和兩張可合體的隊友牌都參與牌型才發動。", (DOUBLE,)),
        Strategy("combined", "W 合體 ＋ 絶発", "先判斷 W 合體，再考慮攻擊卡絶発。", (DOUBLE, ABSOLUTE)),
    )
}


def options(items, *, fusion=False):
    result = []
    for s in STRATEGIES.values():
        reason = s.disabled(items, fusion=fusion)
        result.append(
            {
                "id": s.key,
                "label": s.label,
                "description": s.description,
                "enabled": not reason,
                "reason": reason,
                "priority": [r.skill for r in s.rules],
            }
        )
    return result
