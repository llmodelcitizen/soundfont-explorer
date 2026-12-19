"""Independent, metadata-only checks. Never emit names, events, URIs, or headers."""
import json
import os
from datetime import datetime, timedelta, UTC

from archive import Archive
from collector import client, instances
from sources import DAY, month


def recent(s3, bucket, prefix, since):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        if any(x["Size"] and x["LastModified"] >= since for x in page.get("Contents", [])):
            return True
    return False


def warnings(archive, cfg, now, running):
    day = now.date()
    if not next(archive.keys(f"completions/daily/{day}/"), None):
        yield "missing-completion"
    traffic = False
    for offset in range(1, 4):
        record = archive.latest(f"metrics/cloudfront/{day - DAY * offset}/3600")
        if record and any(x["count"] for x in record["objects"]):
            traffic = True
    if not traffic:
        yield "no-traffic-observations"
    if not recent(archive.s3, archive.bucket, "cloudfront/", now - DAY * 2):
        yield "delivery-stale" if traffic else "delivery-unconfirmed"
    if any(x["project"] == cfg["project"][0] + "-admin" and
           x["launched"] < now - timedelta(minutes=20) for x in running):
        if not recent(archive.s3, archive.bucket, "admin/", now - timedelta(minutes=20)):
            yield "active-admin-stale"
    for kind in ("project", "logging"):
        parts = [archive.latest(f"billing/MONTHLY/{month(day, offset)}/{kind}/{tag}")
                 for tag in cfg["project"] for offset in (-1, 0)]
        if not any(m and any(ref["count"] for ref in m["objects"]) for m in parts):
            yield kind + "-billing-unconfirmed"


def handler(event, context):
    try:
        cfg = json.loads(os.environ["SOURCES"])
        archive = Archive(client("s3"), cfg["archive"])
        alerts = list(warnings(archive, cfg, datetime.now(UTC), instances(cfg)))
    except Exception:
        raise RuntimeError("monitor failed") from None
    if alerts:
        raise RuntimeError(",".join(alerts))
    return {"healthy": True}
