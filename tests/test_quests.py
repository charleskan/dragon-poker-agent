import unittest

from drapo.runtime import Runs


def page(label):
    return label, {'op':'tap','x':50,'y':60}


class SelectedMenu(unittest.TestCase):
    def setUp(self):
        self.path=('special','festival','difficulty','depart')
        self.runs=Runs(2,require_home=True,steps=self.path)

    def accept(self,label):
        self.assertTrue(self.runs.allowed(page(label)),label)
        self.runs.commit(page(label))

    def test_only_permitted_order(self):
        self.accept('startup_retry')
        self.accept('start')
        self.accept('daily_bonus')
        self.accept('collab_bonus')
        self.accept('clear_notice')
        self.assertFalse(self.runs.home_verified)
        for current in self.path:
            for name in (*self.path,'dungeon','everyone','area','stage','grassland','results'):
                self.assertEqual(self.runs.allowed(page(name)),current==name,name)
            self.accept(current)
            self.assertTrue(self.runs.home_verified)
            self.assertFalse(self.runs.allowed(page('collab_bonus')))
            self.assertFalse(self.runs.allowed(page('daily_bonus')))
        self.assertTrue(self.runs.in_battle)
        self.assertEqual(self.runs.started,1)
        self.assertFalse(self.runs.allowed(page('depart')))
        self.assertFalse(self.runs.returned(page('festival')))

    def test_repeat_only_after_confirmed_menu(self):
        for name in self.path:
            self.accept(name)
        self.accept('level_energy')
        self.accept('results')
        self.accept('teammates')
        for blocked in ('dungeon','grassland','depart','teammates','results'):
            self.assertFalse(self.runs.returned(page(blocked)))
        self.assertTrue(self.runs.returned(page('difficulty')))
        self.assertFalse(self.runs.returned(page('difficulty')))
        self.assertEqual(self.runs.finished,1)
        self.assertFalse(self.runs.allowed(page('depart')))
        self.accept('difficulty')
        self.accept('depart')
        self.accept('results')
        self.assertTrue(self.runs.returned(page('special')))
        self.assertEqual(self.runs.finished,2)
        self.assertFalse(self.runs.allowed(page('special')))
