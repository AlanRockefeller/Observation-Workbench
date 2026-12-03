"""Local-index suggestions must not hide taxa only the network knows."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from observation_workbench.services.local_taxonomy import LocalTaxonMatch
from observation_workbench.ui.taxon_autocomplete import TaxonAutocompleteField


class _FakeLocal:
    ready = True

    def __init__(self, matches):
        self._matches = matches
        self.remembered = []

    def search(self, query, limit=7):
        return list(self._matches)

    def remember(self, match):
        self.remembered.append(match)


class _FakeClient:
    def __init__(self, results):
        self.results = results
        self.queries = []

    def get_taxa_autocomplete(self, q, per_page=10):
        self.queries.append(q)
        return {"results": self.results}


class _SyncPool:
    def start(self, worker):
        worker.run()


PANDORA = LocalTaxonMatch(1691039, "Pandora heteropterae", "", "species")
HETEROPTERA = {"id": 61267, "name": "Heteroptera", "rank": "suborder"}


class TaxonAutocompleteLocalFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _field(self, local_matches, remote_results):
        client = _FakeClient(remote_results)
        local = _FakeLocal(local_matches)
        field = TaxonAutocompleteField(client, local_taxonomy=local)
        field._pool = _SyncPool()
        self.addCleanup(field.deleteLater)
        return field, client, local

    def _type(self, field, text):
        field.line_edit.setText(text)
        field._text_edited(text)

    def test_prefix_only_local_hit_still_asks_network_and_selects_exact(self):
        field, client, local = self._field([PANDORA], [HETEROPTERA])
        self._type(field, "Heteroptera")
        # Local suggestion is shown at once and the network search is queued.
        self.assertEqual([i.taxon_id for i in field._items], [1691039])
        self.assertTrue(field._timer.isActive())

        field._timer.stop()
        field._start_search()

        self.assertEqual(client.queries, ["Heteroptera"])
        self.assertIsNotNone(field.selected_item)
        self.assertEqual(field.selected_item.taxon_id, 61267)
        self.assertEqual(local.remembered[0].taxon_id, 61267)

    def test_partial_query_merges_local_first_then_network(self):
        field, client, _local = self._field(
            [PANDORA], [HETEROPTERA, {"id": 1691039, "name": "Pandora heteropterae"}]
        )
        self._type(field, "Heteropt")
        field._timer.stop()
        field._start_search()
        self.assertIsNone(field.selected_item)
        self.assertEqual([i.taxon_id for i in field._items], [1691039, 61267])

    def test_exact_local_match_skips_network(self):
        amanita = LocalTaxonMatch(47347, "Amanita", "", "genus")
        field, client, _local = self._field([amanita], [])
        self._type(field, "amanita")
        self.assertFalse(field._timer.isActive())
        self.assertEqual(field.selected_item.taxon_id, 47347)
        self.assertEqual(client.queries, [])

    def test_network_failure_keeps_local_suggestions(self):
        field, client, _local = self._field([PANDORA], [])
        client.get_taxa_autocomplete = lambda q, per_page=10: 1 / 0
        statuses = []
        field.search_status_changed.connect(statuses.append)
        self._type(field, "Heteroptera")
        field._timer.stop()
        field._start_search()
        self.assertEqual([i.taxon_id for i in field._items], [1691039])
        self.assertNotIn("Taxon search is temporarily unavailable. Try again.", statuses)

    def test_escape_keeps_suggestions_closed_when_network_results_arrive(self):
        field, _client, _local = self._field(
            [PANDORA], [HETEROPTERA, {"id": 1691039, "name": "Pandora heteropterae"}]
        )
        field.show()
        self.addCleanup(field.hide)
        self._type(field, "Heteropt")
        self.assertTrue(field._suggestions.isVisible())
        QTest.keyClick(field.line_edit, Qt.Key.Key_Escape)
        self.assertFalse(field._suggestions.isVisible())

        field._timer.stop()
        field._start_search()
        self.assertEqual([i.taxon_id for i in field._items], [1691039, 61267])
        self.assertFalse(field._suggestions.isVisible())

        QTest.keyClick(field.line_edit, Qt.Key.Key_Down)
        self.assertTrue(field._suggestions.isVisible())


if __name__ == "__main__":
    unittest.main()
