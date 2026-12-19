"""AWS SDK only at runtime. Local and scheduled entry points share the task planner."""
import argparse
import json
import os
from datetime import date, datetime, UTC

from archive import Archive, digest, encode, stamp
from sources import DAY, TIERS, costs, dates, log_day, metric_chunk, month, windows

SOURCES = ("cloudfront", "operations", "storage", "billing", "logs", "catalog")


def client(service):
    import boto3
    from botocore.config import Config
    return boto3.client(service, region_name="us-east-1",
                        config=Config(retries={"mode": "standard", "total_max_attempts": 7},
                                      connect_timeout=5, read_timeout=30))


def plan(cfg, sources, start, end, now, daily=False):
    for source in sources:
        if source in ("cloudfront", "operations", "storage"):
            for period in ([86400] if source == "storage" else TIERS):
                since = start
                if daily:
                    # Sweep the older data in rotating UTC stripes, before each retention cliff.
                    span = TIERS.get(period, 455)
                    width = {60: 1, 300: 5, 3600: 30, 86400: 30}[period]
                    # Include the last full day even when the rolling boundary moves mid-run.
                    age = (end.toordinal() % ((span + width - 1) // width)) * width
                    until = min(end - DAY * age, start)
                    since = max(end - DAY * (age + width + 1), end - DAY * (span - 1))
                    if since > end - DAY * (span - 1):
                        cliff = end - DAY * (span - 1)
                        yield from ((source, a, b, period) for a, b in windows(cliff, cliff + DAY, now, period))
                    yield from ((source, a, b, period) for a, b in windows(since, until, now, period))
                    since = start
                yield from ((source, a, b, period) for a, b in windows(since, end, now, period))
        elif source == "logs":
            for group, created in cfg["groups"].items():
                first = date.fromisoformat(created)
                if daily:
                    # Recheck an older day as well as the full late-ingestion overlap.
                    repair = end - DAY * (16 + (end.toordinal() // 2) % 60)
                    if repair >= first:
                        yield source, group, repair
                for day in dates(max(first, start - DAY * 12 if daily else start), end):
                    yield source, group, day
        elif source == "billing":
            first = month(end, -1) if daily else start
            for grain in ("DAILY", "MONTHLY"):
                begin = first if grain == "DAILY" else month(first)
                for project in cfg["project"]:
                    for logging in (False, True):
                        if logging and not daily and not cfg.get("logging_since"):
                            continue
                        yield source, begin, end + DAY if daily else end, grain, project, logging
        elif source == "catalog":
            yield source, now.date()


def execute(cfg, clients, archive, task, **resume):
    source, *args = task
    if source == "billing":
        costs(clients["ce"], archive, cfg, *args)
    elif source == "logs":
        return log_day(clients["logs"], archive, *args, **resume)
    elif source == "catalog":
        from catalog_map import capture
        capture(clients["s3"], archive, cfg["site"], *args)
    else:
        metric_chunk(clients["cloudwatch"], archive, cfg, source, *args)


def run(cfg, tasks, job, context=None):
    clients = {service: client(service) for service in ("s3", "ce", "cloudwatch", "logs")}
    archive = Archive(clients["s3"], cfg["archive"])
    if clients["s3"].get_bucket_versioning(Bucket=cfg["archive"])["Status"] != "Enabled":
        raise RuntimeError("versioning required")
    prefix = "checkpoints/" + job
    completed = {key.split("/")[-2] for key in archive.keys(prefix + "/")}
    for i, task in enumerate(tasks):
        if context and context.get_remaining_time_in_millis() < 120000:
            return i
        key = digest(encode([str(x) for x in task]))
        if key in completed:
            continue
        try:
            result = execute(cfg, clients, archive, task, context=context, checkpoint=prefix + "/pages/" + key)
            if result is False:
                return i
        except Exception as error:
            if context:
                print("failed", task[0], type(error).__name__)
            raise
        archive.put(prefix + "/" + key, [dict(task=[str(x) for x in task])])
        if not context and (i % 10 == 0 or i == len(tasks) - 1):
            print(task[0], i + 1, "/", len(tasks), flush=True)
    archive.put("completions/" + job, [dict(tasks=len(tasks), job=job)])
    return len(tasks)


def instances(cfg):
    for page in client("ec2").get_paginator("describe_instances").paginate(
            Filters=[dict(Name="tag:project", Values=cfg["project"]),
                     dict(Name="instance-state-name", Values=["running"])]):
        for reservation in page["Reservations"]:
            for instance in reservation["Instances"]:
                project = next(t["Value"] for t in instance["Tags"] if t["Key"] == "project")
                yield dict(id=instance["InstanceId"], project=project, launched=instance["LaunchTime"])


def handler(event, context):
    try:
        cfg = json.loads(os.environ["SOURCES"])
        now = datetime.fromisoformat(event["time"]).astimezone(UTC)
        end = now.date()
        inventory = Archive(client("s3"), cfg["archive"])
        snapshot = inventory.latest(f"inventory/{end}")
        if not snapshot:
            cfg["instances"] = sorted(x["id"] for x in instances(cfg))
            inventory.save(f"inventory/{end}", [cfg], stamp())
        else:
            cfg = next(inventory.rows(snapshot))
        tasks = list(plan(cfg, SOURCES, end - DAY * 3, end, now, daily=True))
        kind = "manual" if event.get("manual") else "daily"
        index = run(cfg, tasks, kind + "/" + str(end), context=context)
        return {"time": event["time"], "manual": kind == "manual", "cursor": index, "done": index == len(tasks)}
    except Exception:
        raise RuntimeError("collection incomplete") from None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=argparse.FileType())
    parser.add_argument("--source", choices=SOURCES, action="append", required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--backfill", action="store_true", help="write data, otherwise dry run")
    parser.add_argument("--run", default="initial", help="reuse to resume, change to refresh")
    args = parser.parse_args()
    cfg = json.load(args.config)
    now = datetime.now(UTC)
    if not args.start < args.end <= now.date() or not args.run.replace("-", "").isalnum():
        parser.error("use complete UTC days and an alphanumeric run name")
    tasks = list(plan(cfg, args.source, args.start, args.end, now))
    print("tasks", len(tasks), "write" if args.backfill else "dry run")
    if args.backfill:
        job = f"backfill/{args.run}/{args.start}-{args.end}/{'-'.join(args.source)}"
        run(cfg, tasks, job)


if __name__ == "__main__":
    main()
