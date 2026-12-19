import io
import unittest
from datetime import date, datetime, UTC
from unittest.mock import Mock

from archive import Archive
from sources import DAY, TIERS, log_day, windows, pages, costs


class Existing(Exception):
    response = {"Error": {"Code": "PreconditionFailed"}}


class Store:
    def __init__(self):
        self.files = {}
        self.fail = False

    def put_object(self, Key, Body, ChecksumSHA256, IfNoneMatch, **kwargs):
        assert IfNoneMatch == "*"
        if Key in self.files:
            raise Existing
        if self.fail and Key.startswith("manifests/"):
            raise TimeoutError
        self.files[Key] = Body, ChecksumSHA256

    def head_object(self, Key, **kwargs):
        return dict(VersionId="1", ChecksumSHA256=self.files[Key][1])

    def get_object(self, Key, **kwargs):
        return dict(Body=io.BytesIO(self.files[Key][0]))

    def get_paginator(self, name):
        return self

    def paginate(self, Prefix, **kwargs):
        yield dict(Contents=[dict(Key=k) for k in self.files if k.startswith(Prefix)])


class Collection(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.archive = Archive(self.store, "archive")

    def test_windows(self):
        now = datetime(2026, 12, 19, 14, 11, 17, tzinfo=UTC)
        for period, age in TIERS.items():
            ranges = list(windows(now.date()-DAY*500, now.date(), now, period))
            self.assertGreater(ranges[0][0], now-DAY*age)
            self.assertLessEqual((ranges[0][0]-(now-DAY*age)).total_seconds(), period)
            for a, b in ranges:
                self.assertLessEqual((b-a).total_seconds(), 1440*period)
                self.assertEqual(a.timestamp() % period, 0)
            self.assertEqual([b for a,b in ranges[:-1]], [a for a,b in ranges[1:]])

    def test_partial_retry_duplicate_late(self):
        self.store.fail = True
        with self.assertRaises(TimeoutError):
            self.archive.save("data", [{"value": 0}], "1")
        self.assertIsNone(self.archive.latest("data"))
        self.store.fail = False
        for i in ("2", "3"):
            self.archive.save("data", [{"value": 0}], i)
        self.assertEqual(len(self.store.files), 2)
        self.archive.save("data", [{"value": 1}], "4")
        self.assertEqual(list(self.archive.rows(self.archive.latest("data")))[0]["value"], 1)

    def test_empty_page_duplicate(self):
        logs = Mock()
        e = dict(eventId="one", message="", timestamp=0, ingestionTime=1, logStreamName="s")
        logs.filter_log_events.side_effect = [dict(events=[e], nextToken="a"),
            dict(events=[], nextToken="b"), dict(events=[e])]
        m = log_day(logs, self.archive, "group", date.today())
        self.assertEqual(len(list(self.archive.rows(m))), 1)

    def test_billing_filter_and_corrections(self):
        ce = Mock()
        day = date(2026, 1, 1)
        for amount in ("9.99", "10.01"):
            ce.get_cost_and_usage.side_effect = [
                dict(ResultsByTime=[], NextPageToken="token"),
                dict(ResultsByTime=[dict(TimePeriod=dict(Start=str(day), End=str(day+DAY)),
                    Estimated=False, Groups=[dict(Keys=["service", "usage"],
                        Metrics=dict(UnblendedCost=dict(Amount=amount, Unit="USD"),
                                     UsageQuantity=dict(Amount="1", Unit="GB")))])])]
            costs(ce, self.archive, dict(project=["test"]), day, day+DAY, "DAILY", "test", True)
            self.assertEqual(len(ce.get_cost_and_usage.call_args.kwargs["Filter"]["And"]), 3)
            rows = list(self.archive.rows(self.archive.latest("billing/DAILY/2026-01-01/logging/test")))
            self.assertEqual(rows[0]["amount"], amount)

    def test_throttle_and_checkpoint(self):
        import collector
        from unittest.mock import patch
        self.store.get_bucket_versioning = lambda **kw: {"Status": "Enabled"}
        jobs = [("logs", "group", n) for n in [1, 2, 3]]
        with patch.object(collector, "client", return_value=self.store), patch.object(
                collector, "execute", side_effect=[None, TimeoutError, None, None]) as execute:
            with self.assertRaises(TimeoutError):
                collector.run({"archive": "archive"}, jobs, "test")
            self.assertFalse(list(self.archive.keys("completions/")))
            collector.run({"archive": "archive"}, jobs, "test")
            collector.run({"archive": "archive"}, jobs, "test")
            self.assertEqual([call.args[-1][-1] for call in execute.call_args_list], [1, 2, 2, 3])

    def test_no_activity(self):
        from monitor import warnings
        alerts = list(warnings(self.archive, {"project": ["site"]}, datetime.now(UTC), []))
        self.assertIn("missing-completion", alerts)
        self.assertIn("logging-billing-unconfirmed", alerts)
        self.assertNotIn("active-admin-stale", alerts)

    def test_catalog_allowlist(self):
        from catalog_map import project
        doc = project(dict(id="s", set="set"), dict(song="s", schema=1, groups=[],
                      variants={"v": dict(render_hash="aaa", metadata="omitted")}))
        self.assertNotIn("omitted", str(doc))

    def test_resume_log_page(self):
        logs = Mock()
        ctx = Mock()
        ctx.get_remaining_time_in_millis.return_value = 30000
        one = dict(eventId="one", message="", timestamp=0, ingestionTime=1, logStreamName="s")
        logs.filter_log_events.side_effect = [dict(events=[one], nextToken="next"),
            dict(events=[one, dict(one, eventId="two")])]
        args = (logs, self.archive, "group", date.today(), ctx, "checkpoints/job/pages/key")
        self.assertFalse(log_day(*args))
        self.assertFalse(list(self.archive.keys("manifests/log-events/")))
        result = log_day(*args)
        self.assertEqual(logs.filter_log_events.call_args.kwargs["nextToken"], "next")
        self.assertEqual(len(list(self.archive.rows(result))), 2)

    def test_stale_snapshot(self):
        a = self.archive.save("data", [], "2", series=[("a", "b")])
        b = self.archive.save("data", [], "1", series=[("a", "b")])
        self.assertEqual(a["manifest"], b["manifest"])
        with self.assertRaises(RuntimeError):
            self.archive.save("data", [{"value": 1}], "1")
