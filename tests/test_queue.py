import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import scraper


class ResearchQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_patch = patch.object(scraper, "DB", Path(self.tmp.name) / "test.sqlite")
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.cx = scraper.connect()
        self.addCleanup(lambda: self.cx.close())

    def test_queue_survives_restart_in_order(self):
        scraper.save_queue(self.cx, [("Acme", "UK"), ("Beta", ""), ("Acme", "US")])
        self.cx.close()
        self.cx = scraper.connect()
        self.assertEqual(scraper.load_queue(self.cx),
                         [("Acme", "UK"), ("Beta", ""), ("Acme", "US")])

    def test_append_deduplicates_exact_pairs(self):
        scraper.save_queue(self.cx, [("Acme", "UK"), ("Beta", "")])
        count = scraper.save_queue(self.cx, [(" Acme ", " UK "), ("Acme", "US"), ("", "")])
        self.assertEqual(count, 3)
        self.assertEqual(scraper.load_queue(self.cx),
                         [("Acme", "UK"), ("Beta", ""), ("Acme", "US")])

    def test_replace_and_clear_preserve_reviewed_results(self):
        scraper.write_result(self.cx, "Acme", {"domain": "acme.example", "status": "approved"}, country="UK")
        scraper.save_queue(self.cx, [("Acme", "UK")])
        scraper.save_queue(self.cx, [("Beta", "")], replace=True)
        self.assertEqual(scraper.load_queue(self.cx), [("Beta", "")])
        scraper.clear_queue(self.cx)
        self.assertEqual(scraper.load_queue(self.cx), [])
        self.assertEqual(self.cx.execute("SELECT domain, status FROM results").fetchone(),
                         ("acme.example", "approved"))

    def test_empty_replacement_does_not_erase_queue(self):
        scraper.save_queue(self.cx, [("Acme", "UK")])
        scraper.save_queue(self.cx, [("", "")], replace=True)
        self.assertEqual(scraper.load_queue(self.cx), [("Acme", "UK")])

    def test_progress_and_pending_are_country_specific(self):
        queue = [("Acme", "UK"), ("Acme", "US"), ("Beta", ""), ("Gamma", ""), ("Delta", "")]
        saved = [
            {"company": "Acme", "country": "UK", "domain": "acme.example", "status": "approved"},
            {"company": "Beta", "domain": "", "status": "rejected"},
            {"company": "Gamma", "domain": "", "status": "review"},
            {"company": "Delta", "domain": "delta.example", "status": "review"},
            {"company": "Unrelated", "domain": "", "status": "review"},
        ]
        self.assertEqual(scraper.queue_progress(queue, saved),
                         {"pending": 1, "suggested": 1, "unmatched": 1, "approved": 1, "rejected": 1})
        self.assertEqual(scraper.eligible_companies(queue, saved), [("Acme", "US")])
        self.assertEqual(scraper.eligible_companies(queue, saved, True), [("Acme", "US"), ("Gamma", "")])
