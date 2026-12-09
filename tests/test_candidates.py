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

    def test_candidate_export_preserves_evidence_and_escapes_formulas(self):
        candidates = [{
            "rank": 1, "domain": "=HYPERLINK(\"https://bad.example\",\"click\")",
            "confidence": 72, "name_score": 0.8, "country_evidence": "unknown",
            "discovery_sources": ["bing", "wikidata"], "discovery_url": "+CMD|' /C calc'!A0",
            "evidence_url": "https://safe.example/about", "evidence_title": "@SUM(A1:A2)",
            "matched_name": "Acme", "homepage_evidence": "  =1+1",
            "access_error": "\t=cmd", "source_entities": ["https://www.wikidata.org/wiki/Q1"],
            "notes": "-2+3",
        }]
        rows = scraper.candidate_export_rows("Acme", "UK", candidates, "2026-12-02T10:00:00Z",
                                             "=pending", "review")
        row = rows[0]
        self.assertEqual(row["Company"], "Acme")
        self.assertEqual(row["Candidate domain"], "'=HYPERLINK(\"https://bad.example\",\"click\")")
        self.assertEqual(row["Current domain"], "'=pending")
        self.assertEqual(row["Evidence title"], "'@SUM(A1:A2)")
        self.assertEqual(row["Homepage evidence"], "'  =1+1")
        self.assertEqual(row["Access error"], "'" + chr(9) + "=cmd")
        self.assertEqual(row["Notes"], "'-2+3")
        self.assertEqual(row["Discovery sources"], "bing; wikidata")
        self.assertEqual(row["Evidence URL"], "https://safe.example/about")
        self.assertEqual(row["Rank"], 1)
        self.assertEqual(scraper.safe_spreadsheet_cell(-2), -2)
        self.assertEqual(scraper.safe_spreadsheet_cell("normal value"), "normal value")

    def test_saved_result_export_escapes_formulas_without_mutating_records(self):
        records = [{
            "company": "=HYPERLINK(\"https://bad.example\",\"click\")",
            "country": "UK",
            "domain": "acme.example",
            "notes": "  @SUM(A1:A2)",
            "evidence_title": "\t=cmd",
            "confidence": 92,
        }]
        safe = scraper.safe_spreadsheet_records(records)
        self.assertEqual(safe[0]["company"], "'=HYPERLINK(\"https://bad.example\",\"click\")")
        self.assertEqual(safe[0]["notes"], "'  @SUM(A1:A2)")
        self.assertEqual(safe[0]["evidence_title"], "'\t=cmd")
        self.assertEqual(safe[0]["domain"], "acme.example")
        self.assertEqual(safe[0]["confidence"], 92)
        self.assertEqual(records[0]["company"], "=HYPERLINK(\"https://bad.example\",\"click\")")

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

    def test_select_saved_candidate_for_review_preserves_provenance(self):
        candidates = [
            {"domain": "a.example", "rank": 1, "confidence": 76,
             "evidence_url": "https://a.example/about", "evidence_title": "Acme contact",
             "matched_name": "Acme UK", "homepage_evidence": "Address in London"},
            {"domain": "b.example", "rank": 2, "confidence": 54},
        ]
        scraper.write_result(self.cx, "Acme", {"domain": "a.example", "status": "review",
                                                  "candidates": candidates}, country="UK")

        selected = scraper.select_candidate_for_review(self.cx, "Acme", " UK ", "b.example")

        row = self.cx.execute(
            """SELECT domain, confidence, evidence_url, evidence_title, matched_name, status, notes
               FROM results WHERE company=? AND country=?""",
            ("Acme", "UK"),
        ).fetchone()
        self.assertEqual(selected, candidates[1])
        self.assertEqual(row[:6], ("b.example", 54, "", "", "", "review"))
        self.assertIn("Manually selected from saved candidate evidence (rank 2) for review.", row[6])
        self.assertEqual(scraper.load_candidate_snapshot(self.cx, "Acme", "UK")[0], candidates)

    def test_candidate_selection_cannot_replace_approved_or_rejected_results(self):
        candidates = [{"domain": "a.example", "rank": 1}]
        for status in ("approved", "rejected"):
            with self.subTest(status=status):
                company = f"Acme {status}"
                scraper.write_result(self.cx, company, {
                    "domain": "original.example", "status": status, "candidates": candidates,
                })
                with self.assertRaisesRegex(ValueError, "cannot be replaced"):
                    scraper.select_candidate_for_review(self.cx, company, "", "a.example")
                row = self.cx.execute(
                    "SELECT domain, status FROM results WHERE company=?", (company,),
                ).fetchone()
                self.assertEqual(row, ("original.example", status))

    def test_candidate_selection_requires_a_saved_candidate(self):
        scraper.write_result(self.cx, "Acme", {
            "domain": "a.example", "status": "review",
            "candidates": [{"domain": "a.example", "rank": 1}],
        })
        before = self.cx.execute("SELECT domain, status FROM results").fetchone()
        with self.assertRaisesRegex(ValueError, "from the saved candidate"):
            scraper.select_candidate_for_review(self.cx, "Acme", "", "other.example")
        with self.assertRaisesRegex(ValueError, "valid public domain"):
            scraper.select_candidate_for_review(self.cx, "Acme", "", "http://127.0.0.1")
        self.assertEqual(self.cx.execute("SELECT domain, status FROM results").fetchone(), before)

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


    def test_manual_candidate_keeps_provenance_without_claiming_verification(self):
        scraper.write_result(self.cx, "Acme", {"domain": "", "status": "review"}, country="UK")
        scraper.write_result(self.cx, "Acme", {
            "candidates": [{"domain": "ranked.example", "rank": 1, "confidence": 64}]
        }, country="UK")
        added = scraper.add_manual_candidate(
            self.cx, "Acme", "UK", "manual.example", "https://registry.example/company/acme",
            "Regional entity page",
        )
        saved, _ = scraper.load_candidate_snapshot(self.cx, "Acme", "UK")
        self.assertEqual(saved[-1], added)
        self.assertEqual(added["confidence"], 0)
        self.assertEqual(added["country_evidence"], "unknown")
        self.assertEqual(added["discovery_sources"], ["manual"])
        self.assertIn("not been independently verified", added["notes"])
        self.assertEqual(added["evidence_url"], "https://registry.example/company/acme")

    def test_manual_candidate_rejects_invalid_urls_duplicates_and_reviewed_records(self):
        scraper.write_result(self.cx, "Acme", {"domain": "", "status": "review"}, country="UK")
        with self.assertRaisesRegex(ValueError, "public HTTP"):
            scraper.add_manual_candidate(self.cx, "Acme", "UK", "manual.example", "http://127.0.0.1")
        scraper.add_manual_candidate(self.cx, "Acme", "UK", "manual.example", "https://source.example")
        with self.assertRaisesRegex(ValueError, "already"):
            scraper.add_manual_candidate(self.cx, "Acme", "UK", "https://manual.example", "https://source.example")
        scraper.write_result(self.cx, "Acme", {"domain": "approved.example", "status": "approved"}, country="UK")
        with self.assertRaisesRegex(ValueError, "Approved or rejected"):
            scraper.add_manual_candidate(self.cx, "Acme", "UK", "another.example", "https://source.example")
