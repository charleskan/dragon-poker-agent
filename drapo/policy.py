"""Exact rank-only expectations under a small, heuristic model of PvE teammates."""
from collections import Counter
from functools import lru_cache

LABELS = "- A 2 3 4 5 6 7 8 9 10 J Q K".split()
RANKS = tuple(range(1, 14))
RUNS = {
    n: tuple(frozenset((s + j - 1) % 13 + 1 for j in range(n))
             for s in range(1, 16 - n))
    for n in (3, 4, 5)
}


def parse(s):
    return tuple(LABELS.index(v.upper()) for v in s.replace(",", " ").split())


@lru_cache(maxsize=8192)
def value(cards):
    """Return a utility proxy and participating ranks, not damage or win odds."""
    counts = Counter(cards)
    freq, r = max((v, k) for k, v in counts.items())
    pairs = frozenset(k for k in counts if counts[k] >= 2)
    if freq == 5:
        return ("lucky_seven" if r == 7 else "five", 5.2 if r == 7 else 4.4, pairs)
    if freq == 4:
        return "four", 3.6, pairs
    if freq == 3 and len(pairs) == 2:
        return "full_house", 3.3, pairs
    for n in (5, 4):
        for run in RUNS[n]:
            if run.issubset(counts):
                return "straight", 3.2 if n == 5 else 3.0, run
    if freq == 3:
        return ("three_seven" if r == 7 else "three", 2.85 if r == 7 else 2.4, pairs)
    if pairs:
        return ("two_pair" if len(pairs) == 2 else "pair",
                2.1 if len(pairs) == 2 else 1.5, pairs)
    for run in reversed(RUNS[3]):
        if run.issubset(counts):
            return "mini", 1.1, run
    return "none", 0., frozenset()


@lru_cache(maxsize=8192)
def chances(cards, teammate):
    # A soft prior only. CPU tends to extend sequences. Humans also play for skills.
    have = frozenset(cards)
    weights = []
    bias = {"cpu": 3.8, "mixed": 1.5, "human": .65}[teammate]
    for r in RANKS:
        progress = max((len(have & run) for run in RUNS[4] if r in run), default=0)
        weights.append(1. + (bias * progress**2 if r not in have else .6 * cards.count(r)))
    total = sum(weights)
    return tuple(w / total for w in weights)


@lru_cache(maxsize=98304)  # Keep CPU and mixed continuations hot at the same time.
def expectation(cards, chosen, teammate):
    """Sum all 13 possible next ranks. Sorted states share the same continuation."""
    if len(cards) == 5:
        kind, utility, active = value(cards)
        # Repeated ranks in a run remain ambiguous in this rank-only model.
        participation = (1. / cards.count(chosen) if kind in ("straight", "mini")
                         else 1.) if chosen in active else 0.
        return utility + .6 * participation + .15 * len(active), float(kind == "straight"), participation
    score = straight = plays = 0.
    for r, weight in zip(RANKS, chances(cards, teammate)):
        child = tuple(sorted(cards + (r,)))
        s, seq, part = expectation(child, chosen, teammate)
        score += weight * s
        straight += weight * seq
        plays += weight * part
    return score, straight, plays


def warm_policy(teammate):
    """Populate all 30,940 continuations for one team model before opening cloud sessions."""
    for rank in RANKS:
        expectation((rank,), rank, teammate)


def decide(field, hand, teammate="mixed"):
    field, hand = tuple(field), tuple(hand)
    if len(field) > 4 or len(hand) != 4 or any(r not in RANKS for r in hand + field):
        raise ValueError("Need 0–4 field cards and exactly 4 valid hand cards")
    if len(set(hand)) != 4 or teammate not in ("cpu", "mixed", "human"):
        raise ValueError("Check hand or teammate type")
    options = []
    for slot, card in enumerate(hand, 1):
        score, straight, plays = expectation(tuple(sorted(field + (card,))), card, teammate)
        options.append(dict(slot=slot, rank=LABELS[card], score=round(score, 4),
                            straight=round(straight, 3), participation=round(plays, 3)))
    return sorted(options, key=lambda o: (-o["score"], o["slot"]))
