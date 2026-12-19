# Private telemetry

Use the existing backend and the linked private overlay described in the
[infra guide](../../README.md). Never publish the archive, snapshots, plans or reports.
The collector uses boto3 from Lambda. Locally use an isolated Python 3.12+ environment
with boto3 installed. Tests and offline replay use only the standard library.

## First deployment and backfill

From the repository root, confirm the caller, us-east-1, live output values, prefix and
both optional gates before any write. Review the saved plan in a private directory. Reject
deletes, replacements, changed names, shorter retention, new expiration rules or interrupted
delivery. Keep the bucket policy deny on version deletes, delete markers and lifecycle
edits. A principal able to replace that policy can still remove the protection.

```bash
umask 077
P=infra/modules/telemetry/lambda
O=infra/live/outputs.json
D=$(mktemp -d)
python3 -m venv "$D/sdk"
PY="$D/sdk/bin/python"
"$PY" -m pip install boto3
aws sts get-caller-identity > "$D/caller"
terraform -chdir=infra/live output -json > "$D/live"
cmp "$O" "$D/live"
python3 -m unittest discover -s "$P/tests" -t "$P"
"$PY" "$P/operator_tools.py" "$O" "$D/audit" --archive-inventory
C="$D/audit/config.json"
END=$(date -u +%F)
START=$(date -u -d '455 days ago' +%F)
"$PY" "$P/collector.py" "$C" --source cloudfront --start "$START" --end "$END"
"$PY" "$P/collector.py" "$C" --source cloudfront --start "$START" --end "$END" --backfill
"$PY" "$P/collector.py" "$C" --source operations --source storage --start "$START" --end "$END" --backfill
"$PY" "$P/collector.py" "$C" --source logs --start "$OLDEST_GROUP_DATE" --end "$END" --backfill
"$PY" "$P/collector.py" "$C" --source billing --start "$FIRST_BILLING_MONTH" --end "$END" --backfill
"$PY" "$P/collector.py" "$C" --source catalog --start "$START" --end "$END" --backfill
```

The operator command reads the deployed collector configuration, compares AWS identities
and snapshots group creation dates, tags, allocation status, delivery and lifecycle settings.
Review project tag ownership and add verified historical instance IDs in the private copy.
For a pre-deployment rescue use the same JSON shape as `local.sources` in main.tf with
`groups` mapping exact names to their UTC creation dates and `instances` an array of verified
IDs. Never add collector groups. Use separate configurations for retired resources. Audit
previous inventory snapshots to resolve renames. Deleted resources that predate inventory
may be undiscoverable.

Use complete UTC dates, end exclusive. Set OLDEST_GROUP_DATE from inventory, and
FIRST_BILLING_MONTH to the first accessible month (first day). Confirm account history
limits with exact project-tag filters. [Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-chart.html)
defaults to 13 prior months plus the current month. To recover extra monthly history on accounts with multi-year data, query MONTHLY
alone using the source adapter. Set `logging_since` to the verified allocation start date in
the private configuration to include the logging subset in a local billing refresh.
Dry runs plan work without API calls. Repeat a command to resume or pass a new
`--run repair-1` to query completed tasks again. Catalog capture always records the current
published index. It cannot reconstruct unobserved earlier releases.

## Schedule and recovery

EventBridge starts the Standard Step Functions workflow at 22:53 UTC. It runs the same
collector with a 15-minute invocation limit, checkpoint continuations, SDK retries and
jittered workflow retries. Successful tasks have durable checksummed checkpoints. Large
event windows additionally checkpoint page tokens near timeout. Expired tokens require
a fresh run ID. The workflow times out after four hours. An exhausted job queues its
UTC trigger time. EventBridge delivery failures also go to the private failure queue.
Queue retention is 14 days. Durable source data and manifests have no expiry.

CloudWatch alarms watch workflow failures, missing successes, queue depth and monitor
invocations/errors. The independent 23:45 UTC monitor checks the daily marker, traffic,
billing, recent CloudFront objects and journal uploads for running admin instances past
startup. Confirm the dedicated SNS health subscription. Check the protected monitor
group for reason codes. No health topic reaches the egress circuit breaker. Delivery can
lag, probes may be absent, an idle site can produce no observations, and an abrupt admin
shutdown can lose an unsent tail. An active instance at another time can escape this
daily check. Check uploads before termination.

To pause, disable only the affected new EventBridge rule. Leave original delivery and all
objects intact. Diagnose the last checkpoint and correct the failure. Start the workflow
with the original event time to resume. Use a fresh local run for repairs. Re-enable the
rule after verifying the completion, alarms and queue. For an independent smoke run use
the private state machine ARN and this input.

```bash
aws stepfunctions start-execution --state-machine-arn "$MACHINE" \
  --input "$(jq -nc --arg time "$(date -u +%FT%TZ)" '{time:$time,manual:true}')"
```

The collector can read metrics, tagged billing, exact source groups, current published
index and immutable set layouts. It can write only to new private prefixes. The monitor
lists delivery metadata and reads selected manifests. Neither reads raw viewer logs.
GetMetricStatistics, GetCostAndUsage and DescribeInstances have broad read scope.
Exact identifiers and project filters in code limit what is retained. Do not grant these
roles to site, admin or CI. No viewer analytics script or browser preference upload exists.

## Format and interpretation

Gzip JSON Lines schema 1 uses SHA-256 of the compressed bytes in each key.
The latest complete revision is the lexicographically greatest UTC start and digest
under the exact `manifests/<partition>/` prefix. Each manifest records its API, collection
time, partition, object versions, counts and checksums. Validate versions and checksums
before reading. Ignore uncommitted data. An unchanged retry reuses its payload.
Keep previous revisions. Use a new isolated directory for recovery.

```bash
"$PY" "$P/operator_tools.py" "$O" "$D/recovered" --recover "$MANIFEST_KEY"
"$PY" "$P/report.py" "$D/input.gz" "$D/report.json" --start "$FROM" --end "$END" \
  --fetch "$(jq -r .logs_bucket.value "$O")" --save-report
python3 "$P/report.py" "$D/input.gz" "$D/offline.json" --start "$FROM" --end "$END"
cmp "$D/report.json" "$D/offline.json"
```

The report pins source manifests and a hash of the report code. It contains UTC daily
observations, peaks, regional usage, error estimates and calendar-month logging coverage.
Use the original snapshot to reproduce an older result after corrections.

* `metrics/cloudfront` and `metrics/operations` partition by date and seconds. Collect
  hourly, five-minute and minute observations across the [rolling 455/63/15-day windows](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricStatistics.html).
  The S3 storage series are daily. Read the last three days and rotating older windows.
  The first partial day can be sparse. Missing intervals stay unknown. Prefer hourly sums
  with lower-period fallback per hour. Flag disagreements and never sum across tiers.
  Error percentages are averages, so implied counts are estimates. No paid detailed
  metrics are enabled. Short-lived EC2 resources may not appear at the daily inventory.
  Account usage quotas and unscoped shared metrics are excluded.
* `billing` separates daily and monthly service/usage rows by project and logging scope.
  Store decimal strings with original quantity units, currency and estimate flag.
  Refresh current and previous months. Report billed edge regions separately from
  origin transfer, invalidations and other charges. Edge regions do not locate viewers.
* `log-events` partitions by event day and source group. Keep stream, event ID, original
  message and both millisecond timestamps private. Deduplicate by group and event ID.
  Refresh 15 complete days and a rotating older window. Empty manifests indicate a
  completed query with no returned events. They cannot prove that earlier events never
  existed. Preserve the original groups, including both diagnostic groups, indefinitely.
* `catalog` maps the published catalog version and set paths to song, pack, slot and
  render identifiers. Resolve scrub paths as `a/<song>/g/<pack>/<slice>.pk` and listen
  paths as `a/<song>/l/<render>/<slice>.opus`. Prefetch, retries and byte ranges mean
  neither requests nor IP counts establish people or playback.

## Viewer privacy and rollout

Verify the published About disclosure in the live index and referenced bundle before
setting `viewer_disclosure_verified = true` in the overlay. Keep the flag enabled thereafter.
Require an in-place delivery update with all prior fields intact. If a replacement is
planned, preserve the existing delivery and prove a parallel destination first.
Only authorized operators run the following checks. Use the probe day even if delivery
arrives the next day.

```bash
"$PY" "$P/access.py" "$O" "$PROBE_DAY" --probe "$D/probe"
"$PY" "$P/access.py" "$O" "$PROBE_DAY" --verify "$D/probe"
```

The first verified times go to `verification/fields`. Retry verification after delivery
lag. With no probe arguments the reader aggregates a day, tolerating absent historical
fields. It stores only private country, browser-family and referring-host counts.
Do not display paths, IPs, headers or full URLs. Referrers may contain secrets even
with request queries and cookies excluded. Country is IP-derived. CloudFront's rolling
[60-day viewer reports](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/viewers-reports.html) have a console CSV download and no supported automatic export
identified. Older visitor fields cannot be reconstructed.

## Logging allocation

The secondary `explorer-logging` tag is limited to dedicated resources. Keep project tags.
Once `aws ce list-cost-allocation-tags --tag-keys explorer-logging` returns the key, set
`logging_tag_available = true` permanently in the private overlay. Review and apply the
activation plan and refresh private outputs. Allow up to a day each for [key discovery and
billing refresh](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/activating-tags.html). Archive another inventory, verify coverage by service for each project,
and record the first attributed period. Never read a missing charge as zero.

The separate monthly [AWS Budget](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-best-practices.html) uses actual unblended USD greater than 100% of $10,
with direct email only. Include applicable discounts, credits and refunds. Exclude tax
and support. No forecast or spend-based action. AWS may revise current costs and
notifications can lag. The offline calculation excludes estimated periods entirely.
Check archive storage including older versions, request and transfer charges, Logs
ingestion, storage and delivery, queries, Lambda, queues, scheduling and alerting.
Free tiers, unsupported allocation, shared delivery, account-level API charges and
untagged activity can all leave gaps. Excluded project usage is listed separately.
Never allocate the whole distribution, render fleet or admin instance to logging.
