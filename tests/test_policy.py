"""Compare the cached policy to a direct sum over ordered rank draws."""
from itertools import product
import unittest
from drapo.policy import RANKS, chances, decide, expectation, parse, value, warm_policy


class Expectations(unittest.TestCase):
    def test_ace_is_high_when_both_minis_possible(self):
        self.assertEqual(value(parse('Q K A 2 3'))[2],frozenset(parse('Q K A')))
        self.assertEqual(value(parse('A 2 3 8 Q'))[2],frozenset(parse('A 2 3')))

    def test_three_future_turns_vs_explicit_enumeration(self):
        for team in ('cpu','mixed','human'):
            score=straight=part=mass=0.
            for ranks in product(RANKS,repeat=3):
                cards=(5,7)
                prob=1.
                for rank in ranks:
                    prob*=chances(tuple(sorted(cards)),team)[rank-1]
                    cards+=(rank,)
                kind,util,active=value(tuple(sorted(cards)))
                share=0. if 7 not in active else (1./cards.count(7) if kind in ('straight','mini') else 1.)
                score+=prob*(util+.6*share+.15*len(active))
                part+=prob*share
                straight+=prob*(kind=='straight')
                mass+=prob
            self.assertAlmostEqual(mass,1.)
            for total,actual in zip((score,straight,part),expectation((5,7),7,team)):
                self.assertAlmostEqual(actual,total,places=10)

    def test_cache_covered_for_one_team(self):
        expectation.cache_clear()
        warm_policy('cpu')
        stats=expectation.cache_info()
        self.assertEqual(stats.currsize,30940)
        for field in [(),(2,),(5,6),(5,6,8),(1,1,13,12)]:
            options=decide(field,(2,7,10,13),'cpu')
            self.assertTrue(all(0<=item['participation']<=1 and 0<=item['straight']<=1 for item in options))
        self.assertEqual(stats.misses,expectation.cache_info().misses)
