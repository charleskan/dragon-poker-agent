"""VMOS binds and reads the lobby without opening the inventory."""
from threading import Event
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from .http import Problem
from .jobs import validate_choice
from .vmos_visit import VmosVisit


class VisitTests(SimpleTestCase):
    def test_bind_and_sync_end_on_the_lobby(self):
        for enrol in (Event(), None):
            visit = VmosVisit(Mock(), Mock(), enrol=enrol)
            visit.bind, visit.login, visit.inventory, visit.scan = Mock(), Mock(), Mock(), Mock()
            self.assertEqual(visit.session(), 1)
            (visit.bind if enrol else visit.login).assert_called_once()
            visit.inventory.assert_not_called()
            visit.scan.assert_not_called()

    def test_only_explicit_scan_opens_events(self):
        visit = VmosVisit(Mock(), Mock(), events_only=True)
        visit.login, visit.inventory, visit.scan = Mock(), Mock(), Mock()
        visit.scan_error = ""
        self.assertEqual(visit.session(), 1)
        visit.login.assert_called_once()
        visit.scan.assert_called_once()
        visit.inventory.assert_not_called()

    def test_independent_optional_group_numbers(self):
        tenant = Mock(provider="vmos", profile={}, limit=5)
        base = dict(id="grass", count=1, sp="off")
        with patch("portal.jobs.catalogue_for", return_value={"grass": Mock(key="grass", unlock=None)}):
            for groups in ({}, {"deckGroup": 5}, {"spGroup": 2}, {"deckGroup": 12, "spGroup": 4}):
                values = dict(base, **groups)
                self.assertEqual(validate_choice(tenant, values, live=False), values)
            for invalid in (0, -2, 1.5, True):
                with self.assertRaises(Problem):
                    validate_choice(tenant, dict(base, deckGroup=invalid), live=False)
