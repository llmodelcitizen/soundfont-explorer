from datetime import date
import unittest

from archive import unpack
from report import build, category, logging_cost, traffic


def point(period, value, minute="00"):
    return dict(metric="Requests", timestamp=f"2026-12-01T00:{minute}:00+00:00", period=period,
                statistic="Sum", unit="Count", value=value, dimensions={"DistributionId": "site"})


def charge(usd, estimated=False):
    return dict(service="Storage", amount=usd, currency="USD", estimated=estimated)


class Reports(unittest.TestCase):
    def test_tiers(self):
        result = traffic([point(60, 2), point(60, 3, "01"), point(300, 5), point(3600, 5)])
        self.assertEqual(result["totals"]["Requests"], 5)
        self.assertIsNone(result["totals"]["BytesDownloaded"])
        self.assertEqual(traffic([point(60, 0)])["totals"]["Requests"], 0)
        self.assertIn("resolution totals differ", traffic([point(60, 1), point(3600, 4)])["warnings"])
        with self.assertRaises(ValueError):
            traffic([point(60, 1), point(60, 2)])

    def test_cost(self):
        for value, expected in [("9.99", False), ("10.00", False), ("10.01", True)]:
            observed = logging_cost([charge(value), charge("100", True)])
            self.assertEqual(observed["greaterThanTen"], expected)
            self.assertEqual(logging_cost([charge(value), charge("100", True)]), observed)
        for rows in [[], [charge("100", True)], [dict(charge("30"), currency="EUR")]]:
            self.assertIsNone(logging_cost(rows)["usd"])
            self.assertIsNone(logging_cost(rows)["greaterThanTen"])

    def test_month_change(self):
        def record(day, kind, value):
            return dict(manifest="ref", record=dict(partition=f"billing/MONTHLY/{day}/{kind}/site"),
                        rows=[charge(value)])
        records = [record("2026-11-01", "logging", "10.01"),
                   record("2026-12-01", "project", "200")]
        result = build(records, date(2026, 11, 30), date(2026, 12, 2))
        self.assertTrue(result["calendarMonthLogging"]["2026-11-01"]["greaterThanTen"])
        self.assertIsNone(result["calendarMonthLogging"]["2026-12-01"]["greaterThanTen"])
        with self.assertRaises(ValueError):
            build(records * 2, date(2026, 11, 30), date(2026, 12, 2))

    def test_schema(self):
        import gzip
        with self.assertRaises(ValueError):
            list(unpack(gzip.compress(b'{"schema":2}')))

    def test_region(self):
        self.assertEqual(category("EU-DataTransfer-Out-OBytes"), ("EU", "origin-transfer"))
        self.assertEqual(category("US-DataTransfer-Out-Bytes"), ("US", "viewer-transfer"))
        self.assertEqual(category("CA-Requests-Tier2-HTTPS"), ("CA", "requests"))
        self.assertEqual(category("Invalidations")[1], "invalidations")

    def test_unattributed(self):
        rows = [dict(charge("10.01"), project="site", usage="bytes")]
        result = logging_cost([], rows)
        self.assertIsNone(result["usd"])
        self.assertEqual(len(result["unattributedProjectUsage"]), 1)

    def test_access_absent_fields_and_exclusions(self):
        from access import aggregate
        data, first = aggregate([{"x-edge-request-id": "a"}] * 2)
        self.assertFalse(first)
        self.assertEqual([r["requests"] for r in data], [1, 1, 1])
        self.assertTrue(all(r["value"] == "unknown" for r in data))
        with self.assertRaises(ValueError):
            aggregate([{"cs-uri-query": None}])
