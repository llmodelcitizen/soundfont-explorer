"""Operator-only CloudFront v2 reader. No raw output, including on malformed input."""
from collections import Counter
from datetime import datetime, UTC
import gzip
import ipaddress
import json
import re
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from archive import Archive, stamp
from collector import client

FIELDS = ("c-ip", "cs(User-Agent)", "cs(Referer)", "c-country")
FORBIDDEN = ("cs(Cookie)", "cs-uri-query")


def family(agent):
    for token, label in [("Edg/", "Edge"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"),
                         ("Safari/", "Safari")]:
        if token in agent:
            return label
    return "other" if agent and agent != "-" else "unknown"


def domain(value):
    try:
        parsed = urlsplit(unquote(value))
        host = parsed.hostname
        if parsed.scheme in ("https", "http") and host and re.fullmatch("[a-z0-9.-]+", host):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                return host
    except ValueError:
        pass
    return "unknown"


def aggregate(rows, token=None):
    seen = set()
    summary = Counter()
    first = {}
    for row in rows:
        if set(row).intersection(FORBIDDEN):
            raise ValueError("unexpected sensitive fields")
        identity = row.get("x-edge-request-id")
        if not identity or identity in seen:
            continue
        seen.add(identity)
        agent = row.get("cs(User-Agent)") or ""
        ref = row.get("cs(Referer)") or ""
        country = row.get("c-country") or ""
        country = country if re.fullmatch("[A-Z]{2}", country) else "unknown"
        if token and token in unquote(agent) and token in unquote(ref):
            for name in FIELDS:
                if row.get(name) not in (None, "", "-"):
                    first.setdefault(name, stamp())
        summary["browser", family(unquote(agent))] += 1
        summary["country", country] += 1
        summary["domain", domain(ref)] += 1
    if token and set(first) != set(FIELDS):
        raise ValueError("probe not yet verified")
    return [dict(dimension=k, value=v, requests=n) for (k, v), n in sorted(summary.items())], first


def records(s3, bucket, day):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="cloudfront/"):
        for obj in page.get("Contents", []):
            if not obj["Size"] or obj["LastModified"].date().isoformat() < day:
                continue
            raw = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
            if raw.startswith(b"\x1f\x8b"):
                raw = gzip.decompress(raw)
            for line in raw.splitlines():
                if line.strip():
                    row = json.loads(line)
                    if row["date"] == day:
                        yield row


def main():
    import argparse
    from datetime import date
    from pathlib import Path
    import os
    parser = argparse.ArgumentParser()
    parser.add_argument("outputs", type=argparse.FileType())
    parser.add_argument("day", type=date.fromisoformat)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", type=Path)
    mode.add_argument("--verify", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    outputs = json.load(args.outputs)
    site = outputs["site_url"]["value"]
    day = str(args.day)
    if args.probe:
        if args.day != datetime.now(UTC).date():
            raise ValueError("probe must use today")
        token = uuid4().hex
        with args.probe.open("x") as out:
            out.write(token)
        request = Request(site + "robots.txt", headers={
            "User-Agent": "DeliveryCheck/" + token, "Referer": site + token})
        with urlopen(request, timeout=15) as response:
            if response.status != 200:
                raise ValueError("probe failed")
        return
    store = Archive(client("s3"), outputs["logs_bucket"]["value"])
    started = stamp()
    data, first = aggregate(records(store.s3, store.bucket, day),
                            args.verify.read_text() if args.verify else None)
    if first:
        if not store.latest("verification/fields"):
            store.save("verification/fields", [first], started)
        print("All four fields verified, prohibited fields absent")
    store.save(f"access-aggregates/{day}", data, started)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Access check incomplete. Check delivery, permissions and schema.") from None
