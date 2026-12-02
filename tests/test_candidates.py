import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import scraper


class CandidateEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_patch = patch.object(scraper, "DB", Path(self.tmp.name) / "test.sqlite")
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.cx = scraper.connect()
        self.addCleanup(lambda: self.cx.close())

    def test_shortlist_survives_reconnect_and_cache_clear(self):
        candidates = [{"domain": "a.example", "rank": 1, "discovery_sources": ["bing", "wikidata"]},
                      {"domain": "b.example", "rank": 2}]
        scraper.write_result(self.cx, "Acme", {"domain": "a.example", "candidates": candidates}, country="UK")
        scraper.clear_research_cache(self.cx)
        self.cx.close()
        self.cx = scraper.connect()
        saved, evaluated = scraper.load_candidate_snapshot(self.cx, "Acme", "UK")
        self.assertEqual(saved, candidates)
        self.assertTrue(evaluated)
        self.assertEqual(scraper.load_candidate_snapshot(self.cx, "Acme", "US"), ([], ""))

    def test_empty_retry_preserves_previous_shortlist(self):
        candidates = [{"domain": "a.example", "rank": 1}]
        scraper.write_result(self.cx, "Acme", {"candidates": candidates})
        before = scraper.load_candidate_snapshot(self.cx, "Acme")
        scraper.write_result(self.cx, "Acme", {"candidates": [], "notes": "Provider unavailable"})
        self.assertEqual(scraper.load_candidate_snapshot(self.cx, "Acme"), before)

    def test_reviewed_result_and_evidence_protected(self):
        candidates = [{"domain": "a.example", "rank": 1}]
        scraper.write_result(self.cx, "Acme", {"domain": "a.example", "status": "approved",
                                              "candidates": candidates})
        before = scraper.load_candidate_snapshot(self.cx, "Acme")
        scraper.write_result(self.cx, "Acme", {"domain": "b.example",
                                              "candidates": [{"domain": "b.example", "rank": 1}]})
        self.assertEqual(scraper.load_candidate_snapshot(self.cx, "Acme"), before)
        self.assertEqual(self.cx.execute("SELECT domain, status FROM results").fetchone(),
                         ("a.example", "approved"))

    def test_lookup_keeps_competing_candidates_and_provenance(self):
        discovered = {
            "a.example": {"href": "https://a.example", "title": "Acme", "search_source": "wikidata",
                          "source_entity": "https://www.wikidata.org/wiki/Q1",
                          "discovery_sources": ["wikidata", "bing"]},
            "b.example": {"href": "https://b.example", "title": "Acme", "search_source": "google"},
        }
        with patch.object(scraper, "discover_candidates", return_value=(discovered, [], False)), \
             patch.object(scraper, "cached_site_evidence",
                          side_effect=[(("Acme", "Acme", "", "https://a.example"), False),
                                       (("Acme", "Acme", "", "https://b.example"), False)]), \
             patch.object(scraper.time, "sleep"):
            result = scraper.lookup("Acme")
        self.assertEqual(result["confidence"], 60)
        self.assertEqual(result["status"], "review")
        self.assertEqual([c["rank"] for c in result["candidates"]], [1, 2])
        self.assertEqual(result["candidates"][0]["discovery_sources"], ["wikidata", "bing"])
        self.assertEqual(result["candidates"][0]["country_evidence"], "unknown")
        self.assertEqual(result["candidates"][0]["source_entities"], ["https://www.wikidata.org/wiki/Q1"])
        self.assertGreater(result["candidates"][0]["confidence"], result["confidence"])

    def test_unavailable_candidate_is_retained_without_suggestion(self):
        discovered = {"a.example": {"href": "https://a.example", "title": "Acme"}}
        with patch.object(scraper, "discover_candidates", return_value=(discovered, [], False)), \
             patch.object(scraper, "cached_site_evidence", return_value=(("", "", "Timeout", "https://a.example"), False)), \
             patch.object(scraper.time, "sleep"):
            result = scraper.lookup("Acme")
        self.assertEqual(result["domain"], "")
        self.assertEqual(result["candidates"][0]["access_error"], "Timeout")
        scraper.write_result(self.cx, "Acme", result)
        self.assertEqual(len(scraper.load_candidate_snapshot(self.cx, "Acme")[0]), 1)
