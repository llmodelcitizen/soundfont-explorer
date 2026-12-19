"""Download a pinned aggregate input snapshot or rebuild a report entirely offline."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import gzip
import json
import os
from pathlib import Path
import re

from archive import Archive, digest, encode, stamp, unpack
from sources import CF, dates, month

DEFINITIONS = {
    "version": 1,
    "traffic": "Hourly observed Sum per UTC day. Finer Sum used only for absent hours.",
    "peak": "Largest observed hourly Requests sum. Partial hours can underestimate.",
    "errors": "Hourly Requests times average percentage divided by 100. Estimate only.",
    "regions": "CloudFront billed edge usage, not viewer countries.",
    "logging": "Tagged unblended USD only. Exclude provisional rows. Coverage may be partial.",
}


def category(usage):
    match = re.fullmatch(r"([A-Z0-9]+)-(.*)", usage)
    region, name = match.groups() if match else ("unknown", usage)
    if name == "DataTransfer-Out-Bytes":
        kind = "viewer-transfer"
    elif name == "DataTransfer-Out-OBytes":
        kind = "origin-transfer"
    elif re.fullmatch(r"Requests-(Tier1|Tier2-HTTPS|HTTPS?-Proxy)", name):
        kind = "requests"
    elif "Invalidation" in usage:
        kind = "invalidations"
    else:
        kind = "other"
    return region, kind


def traffic(rows):
    hours = defaultdict(lambda: defaultdict(list))
    units = {}
    identities = set()
    seen = set()
    for row in rows:
        name, unit = row["metric"], row["unit"]
        if name not in CF:
            continue
        identities.add(row["dimensions"]["DistributionId"])
        if units.setdefault(name, unit) != unit or row["statistic"] != CF[name] or len(identities) != 1:
            raise ValueError("incompatible traffic series")
        key = (name, row["timestamp"], row["period"])
        if key in seen:
            raise ValueError("duplicate point")
        seen.add(key)
        hours[row["timestamp"][:13], name][row["period"]].append(row["value"])

    flags = set()
    values = defaultdict(list)
    estimates = defaultdict(list)
    for (hour, name), tiers in sorted(hours.items()):
        if CF[name] != "Sum":
            continue
        sums = {p: sum(v) for p, v in tiers.items()}
        if len(set(sums.values())) > 1:
            flags.add("resolution totals differ")
        period = max(sums)
        if period != 3600:
            flags.add("missing hourly points")
        values[name].append(sums[period])
        if name == "Requests":
            for label in ("4xxErrorRate", "5xxErrorRate", "TotalErrorRate"):
                rate = hours.get((hour, label), {}).get(3600)
                if rate and period == 3600:
                    estimates[label].append(sums[period] * rate[0] / 100)
                else:
                    flags.add("missing hourly error rate")
    sums = {m: sum(values[m]) if values[m] else None for m, stat in CF.items() if stat == "Sum"}
    counts = {m: len(values[m]) for m in sums}
    if any(n != 24 for n in counts.values()):
        flags.add("sparse hours")
    return dict(totals=sums, units=units, hours=counts, peakRequests=max(values["Requests"], default=None),
                errorEstimates={m: sum(v) for m, v in estimates.items()}, warnings=sorted(flags))


def logging_cost(rows, project_rows=()):
    charges = defaultdict(Decimal)
    excluded = set()
    for x in rows:
        if x["estimated"] is not False or x["currency"] != "USD":
            excluded.add(x["service"])
        else:
            charges[x["service"]] += Decimal(x["amount"])
    total = sum(charges.values()) if charges else None
    allocated = {(x["project"], x["service"], x["usage"]) for x in rows if "project" in x}
    # Only project-scoped line items. Do not guess which unallocated charges are logging.
    gaps = sorted({(x["service"], x["usage"]) for x in project_rows
                   if "project" in x and (x["project"], x["service"], x["usage"]) not in allocated})
    return dict(unattributedProjectUsage=gaps, usd=str(total) if total is not None else None,
                byService={k: str(v) for k, v in charges.items()}, excluded=sorted(excluded),
                greaterThanTen=total > Decimal("10.00") if total is not None else None,
                warning="partial direct attribution" if charges else "no final attributed charges")


def snapshot(archive, start, end):
    latest = {}
    for root in ("metrics/cloudfront", "billing/DAILY", "billing/MONTHLY"):
        for key in archive.keys("manifests/" + root + "/"):
            part = key.rsplit("/", 2)[0].removeprefix("manifests/")
            day = date.fromisoformat(part.split("/")[2])
            if (month(start) if root.endswith("MONTHLY") else start) <= day < end:
                latest[part] = max(key, latest.get(part, ""))

    def read(key):
        record, = archive.read(key)
        return dict(schema=1, manifest=key, record=record, rows=list(archive.rows(record)))

    with ThreadPoolExecutor(8) as pool:
        yield from pool.map(read, sorted(latest.values()))


def build(records, start, end):
    inputs = []
    data = defaultdict(list)
    seen = set()
    for record in records:
        part = record["record"]["partition"]
        if part in seen:
            raise ValueError("multiple revisions")
        seen.add(part)
        inputs.append(record["manifest"])
        a, b, day, *rest = part.split("/")
        kind = "traffic" if a == "metrics" else b + "/" + rest[0]
        data[day, kind].extend(record["rows"])
    daily = []
    months = {}
    for dt in dates(start, end):
        day = str(dt)
        points = traffic(data[day, "traffic"])
        regions = defaultdict(Decimal)
        for x in data[day, "DAILY/project"]:
            if x["service"] == "Amazon CloudFront":
                region, kind = category(x["usage"])
                regions[region, kind, x["unit"], x["estimated"]] += Decimal(x["quantity"])
        if not regions:
            points["warnings"].append("missing regional usage")
        daily.append(dict(day=day, **points, regions=[
            dict(region=r, kind=k, unit=u, estimated=e, quantity=str(value))
            for (r, k, u, e), value in regions.items()]))
        first = str(month(dt))
        if first not in months:
            months[first] = logging_cost(data[first, "MONTHLY/logging"], data[first, "MONTHLY/project"])
    return dict(schema=1, definitions=DEFINITIONS, start=str(start), end=str(end),
                revision=digest(Path(__file__).read_bytes()), inputs=inputs, daily=daily,
                calendarMonthLogging=months)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--fetch", metavar="ARCHIVE")
    parser.add_argument("--save-report", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if args.end <= args.start or (args.save_report and not args.fetch):
        parser.error("require a nonempty range and --fetch when saving to S3")
    if args.fetch:
        from collector import client
        archive = Archive(client("s3"), args.fetch)
        records = list(snapshot(archive, args.start, args.end))
        header = dict(schema=1, start=str(args.start), end=str(args.end))
        with gzip.open(args.snapshot, "xb") as out:
            for record in [header, *records]:
                out.write(encode(record) + b"\n")
    header, *records = unpack(args.snapshot.read_bytes())
    if header["start"] != str(args.start) or header["end"] != str(args.end):
        raise ValueError("snapshot date mismatch")
    result = build(records, args.start, args.end)
    with args.output.open("xb") as out:
        out.write(encode(result) + b"\n")
    if args.save_report:
        archive.save(f"reports/{args.start}/{args.end}", [result], stamp())


if __name__ == "__main__":
    main()
