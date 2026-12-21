# article scanner rule (>=3 distinct accounts posted the mint, >=2 older than 6 months) checked in code.
# OFF until the values are in config.py; these tests turn it on with mock.patch on config. no network.
import os, sys, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)
import config, settings, grok

M = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
NOW = 1793640000.0
OLD, NEW = "2024-01-01T00:00:00Z", "2026-10-30T00:00:00Z"


def post(i, author, created=OLD, mint=True):
    return {"post_id": str(10 ** 6 + i), "created_at": "2026-11-02T16:00:00Z", "author": author,
            "author_created_at": created, "contains_mint": mint}


def lead(ev):
    return {"leads": [{"mint": M, "ticker": "T", "accounts": 3, "evidence": ev}]}


RULE = {"SCAN_MIN_DISTINCT_ACCOUNTS": 3, "SCAN_MIN_AGED_ACCOUNTS": 2, "SCAN_AGED_ACCOUNT_DAYS": 183}


def on(**over):
    vals = {**RULE, **over}
    return mock.patch.multiple(config, create=True, **vals)


class T21_ScanRule(unittest.TestCase):
    def test_off_by_default_keeps_current_behaviour(self):
        if any(hasattr(config, k) for k in RULE):     # approved into config.py: must be exactly the article's rule
            self.assertEqual({k: getattr(config, k) for k in RULE}, RULE)
            self.assertEqual(grok.validate_scan(lead([]), now=NOW), [])
            return
        for k in RULE:
            self.assertIsNone(settings.get(k))
        self.assertEqual(len(grok.validate_scan(lead([]), now=NOW)), 1)

    def test_passes_with_three_accounts_two_aged(self):
        with on():
            ev = [post(1, "a"), post(2, "b"), post(3, "c", created=NEW)]
            self.assertEqual(len(grok.validate_scan(lead(ev), now=NOW)), 1)

    def test_two_accounts_rejected(self):
        with on():
            rej = []
            ev = [post(1, "a"), post(2, "b"), post(3, "A")]       # same author, case-folded
            self.assertEqual(grok.validate_scan(lead(ev), now=NOW, rejected=rej), [])
            self.assertIn("2 distinct accounts", rej[0]["reason"])

    def test_posts_without_the_mint_do_not_count(self):
        with on():
            ev = [post(1, "a"), post(2, "b"), post(3, "c", mint=False)]
            self.assertEqual(grok.validate_scan(lead(ev), now=NOW), [])

    def test_only_one_aged_rejected(self):
        with on():
            rej = []
            ev = [post(1, "a"), post(2, "b", created=NEW), post(3, "c", created=NEW)]
            self.assertEqual(grok.validate_scan(lead(ev), now=NOW, rejected=rej), [])
            self.assertIn("1 accounts with known age", rej[0]["reason"])

    def test_unknown_age_never_counts_as_aged(self):
        with on():
            ev = [post(1, "a"), post(2, "b", created=None), post(3, "c", created="six months ago")]
            self.assertEqual(grok.validate_scan(lead(ev), now=NOW), [])

    def test_entry_rule_still_applies_independently(self):
        # the scan rule is not an entry rule: entry BUY keeps its own 2 posts / 2 authors / mint check
        with on():
            a = {"verdict": "BUY", "confidence": 0.9, "why": "w", "x_read": "x", "posts_last_hour": 4,
                 "contract_matches": True, "evidence": [post(1, "a")]}
            self.assertEqual(grok.validate_entry(a, M, now=NOW)["verdict"], "SKIP")


if __name__ == "__main__":
    unittest.main()
