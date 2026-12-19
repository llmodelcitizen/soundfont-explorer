"""Read only allowlisted resources and exact project tags. Dates are UTC, end exclusive."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, UTC

from archive import stamp

DAY = timedelta(days=1)
TIERS = {3600: 455, 300: 63, 60: 15}
CF = {name: "Sum" for name in ("Requests", "BytesDownloaded", "BytesUploaded")}
CF.update({name: "Average" for name in ("4xxErrorRate", "5xxErrorRate", "TotalErrorRate")})
TAG = "explorer-logging"


def midnight(day):
    return datetime.combine(day, datetime.min.time(), UTC)


def dates(start, end):
    for offset in range((end - start).days):
        yield start + offset * DAY


def month(day, offset=0):
    year, m = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return day.replace(year=year, month=m + 1, day=1)


def windows(start, end, now, period):
    # Round UP at the rolling cutoff. An older StartTime invalidates finer periods.
    cutoff = now - DAY * TIERS.get(period, 455)
    step = timedelta(seconds=period)
    floor = datetime.fromtimestamp(int(cutoff.timestamp()) // period * period, UTC)
    left = max(midnight(start), floor + (step if floor < cutoff else timedelta()))
    stop = min(midnight(end), datetime.fromtimestamp(int(now.timestamp()) // period * period, UTC))
    while left < stop:
        right = min(stop, midnight(left.date()) + step * 1440)
        yield left, right
        left = right


def metrics(cfg, source):
    if source == "cloudfront":
        dims = dict(DistributionId=cfg["distribution"], Region="Global")
        for name, stat in CF.items():
            yield "AWS/CloudFront", dims, name, stat
    elif source == "storage":
        for bucket in cfg["buckets"]:
            yield "AWS/S3", dict(BucketName=bucket, StorageType="AllStorageTypes"), "NumberOfObjects", "Average"
            for storage in ("StandardStorage", "OneZoneIAStorage"):
                yield "AWS/S3", dict(BucketName=bucket, StorageType=storage), "BucketSizeBytes", "Average"
    else:
        for fn in cfg["functions"]:
            for name in ("Invocations", "Errors", "Throttles", "AsyncEventsReceived", "AsyncEventsDropped",
                         "Duration", "ConcurrentExecutions", "AsyncEventAge"):
                stat = {"Duration": "Average", "ConcurrentExecutions": "Maximum",
                        "AsyncEventAge": "Maximum"}.get(name, "Sum")
                yield "AWS/Lambda", dict(FunctionName=fn), name, stat
        for group in cfg["groups"]:
            for name in ("IncomingBytes", "IncomingLogEvents"):
                yield "AWS/Logs", dict(LogGroupName=group), name, "Sum"
        for rule in cfg["rules"]:
            for name in ("Invocations", "FailedInvocations", "TriggeredRules", "MatchedEvents",
                         "InvocationAttempts", "SuccessfulInvocationAttempts",
                         "IngestionToInvocationCompleteLatency", "IngestionToInvocationStartLatency",
                         "IngestionToInvocationSuccessLatency"):
                yield "AWS/Events", dict(RuleName=rule), name, "Average" if name.endswith("Latency") else "Sum"
        for instance in cfg.get("instances", []):
            for name in ("CPUUtilization", "NetworkIn", "NetworkOut", "StatusCheckFailed"):
                yield "AWS/EC2", dict(InstanceId=instance), name, {
                    "CPUUtilization": "Average", "StatusCheckFailed": "Maximum"}.get(name, "Sum")


def metric_chunk(cw, archive, cfg, source, left, right, period):
    started = stamp()
    specs = list(metrics(cfg, source))

    def fetch(spec):
        namespace, dims, name, stat = spec
        data = cw.get_metric_statistics(Namespace=namespace, MetricName=name,
            Dimensions=[dict(Name=k, Value=v) for k, v in dims.items()],
            Period=period, Statistics=[stat], StartTime=left, EndTime=right)
        return [dict(namespace=namespace, region="us-east-1", dimensions=dims, metric=name,
                     statistic=stat, period=period, timestamp=x["Timestamp"].astimezone(UTC).isoformat(),
                     unit=x["Unit"], value=x[stat]) for x in data["Datapoints"]
                if left <= x["Timestamp"] < right]

    by_day = defaultdict(list)
    with ThreadPoolExecutor(max_workers=6) as pool:
        for series in pool.map(fetch, specs):
            for point in series:
                by_day[point["timestamp"][:10]].append(point)
    root = "cloudfront" if source == "cloudfront" else "operations"
    for day in dates(left.date(), (right - timedelta(microseconds=1)).date() + DAY):
        partition = f"metrics/{root}/{day}/{period}"
        rows = by_day[str(day)]
        # Preserve observed points after retention rolls or a source sends a sparse correction.
        prior = archive.latest(partition)
        points = {}
        for row in (list(archive.rows(prior)) if prior else []) + rows:
            key = (row["timestamp"], row["namespace"], row["metric"],
                   tuple(sorted(row["dimensions"].items())), row["statistic"], row["unit"])
            points[key] = row
        archive.save(partition, [points[k] for k in sorted(points)], started,
                     requested=specs, source="GetMetricStatistics/v1")


def pages(call, token, **params):
    while True:
        page = call(**params)
        yield page
        nxt = page.get(token)
        if not nxt:
            return
        if nxt == params.get(token):
            raise RuntimeError("pagination stalled")
        params[token] = nxt


def log_day(logs, archive, group, day, context=None, checkpoint=None):
    started = stamp()
    partition = f"log-events/{day}/{group.lstrip('/')}"
    refs = []
    start = int(midnight(day).timestamp() * 1000)
    seen = set()
    batch = []
    size = 0
    params = dict(logGroupName=group, startTime=start, endTime=start + 86400000, limit=1000)
    if context:
        prior = max(archive.keys(checkpoint + "/"), default=None)
        if prior:
            state, = archive.read(prior)
            params["nextToken"] = state["next"]
            started, refs = state["started"], state["refs"]
            seen.update(e["eventId"] for e in archive.rows({"objects": refs}))
    for page in pages(logs.filter_log_events, "nextToken", **params):
        for event in page["events"]:
            if event["eventId"] in seen:
                continue
            seen.add(event["eventId"])
            batch.append(dict(event, group=group))
            size += len(event["message"])
            if size >= 4000000 or len(batch) >= 5000:
                refs.append(archive.put(partition, batch))
                batch, size = [], 0
        if context and page.get("nextToken") and context.get_remaining_time_in_millis() < 90000:
            if batch:
                refs.append(archive.put(partition, batch))
            archive.put(checkpoint + "/" + stamp(), [
                dict(started=started, refs=refs, next=page["nextToken"])])
            return False
    if batch:
        refs.append(archive.put(partition, batch))
    return archive.commit(partition, refs, started, source="FilterLogEvents/v1")


def costs(ce, archive, cfg, start, end, granularity, project, logging):
    started = stamp()
    filters = [dict(Tags=dict(Key="project", Values=[project], MatchOptions=["EQUALS"]))]
    if logging:
        filters.append(dict(Tags=dict(Key=TAG, Values=[cfg["project"][0]], MatchOptions=["EQUALS"])))
        filters.append({"Not": {"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Tax"]}}})
    params = dict(TimePeriod=dict(Start=str(start), End=str(end)), Granularity=granularity,
                  Filter={"And": filters} if logging else filters[0],
                  Metrics=["UsageQuantity", "UnblendedCost"],
                  GroupBy=[dict(Type="DIMENSION", Key=k) for k in ("SERVICE", "USAGE_TYPE")])
    records = defaultdict(dict)
    status = {}
    for page in pages(ce.get_cost_and_usage, "NextPageToken", **params):
        for result in page["ResultsByTime"]:
            period = result["TimePeriod"]
            day = period["Start"]
            status[day] = dict(end=period["End"], estimated=result.get("Estimated"))
            for group in result["Groups"]:
                service, usage = group["Keys"]
                cost = group["Metrics"]["UnblendedCost"]
                quantity = group["Metrics"]["UsageQuantity"]
                row = dict(start=day, project=project, service=service, usage=usage,
                           amount=cost["Amount"], currency=cost["Unit"], unit=quantity["Unit"],
                           quantity=quantity["Amount"], **status[day])
                key = (service, usage)
                if records[day].setdefault(key, row) != row:
                    raise ValueError("conflicting cost pages")
    kind = "logging" if logging else "project"
    for day, info in status.items():
        part = f"billing/{granularity}/{day}/{kind}/{project}"
        archive.save(part, [records[day][k] for k in sorted(records[day])], started,
                     source="GetCostAndUsage/v1", **info)
    expected = {str(day) for day in dates(start, end) if granularity == "DAILY" or day.day == 1}
    if set(status) != expected:
        raise ValueError("missing billing periods")
