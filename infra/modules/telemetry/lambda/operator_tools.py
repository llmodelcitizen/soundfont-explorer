"""Operator-only inventory and version-pinned recovery. Never print observations."""
import argparse
from datetime import datetime, UTC
import json
import os
from pathlib import Path

from archive import Archive, digest, stamp
from collector import client
from sources import TAG


def inventory(outputs):
    account = client("sts").get_caller_identity()["Account"]
    bucket = outputs["logs_bucket"]
    prefix = bucket.removesuffix("-logs-" + account)
    if prefix == bucket or outputs["bucket"] != prefix + "-site-" + account:
        raise ValueError("caller mismatch")
    dist = client("cloudfront").get_distribution(Id=outputs["distribution_id"])["Distribution"]
    if dist["ARN"].split(":")[4] != account or dist["DomainName"] != outputs["distribution_domain_name"]:
        raise ValueError("distribution mismatch")
    fn = client("lambda").get_function_configuration(FunctionName=prefix + "-telemetry-collect")
    cfg = json.loads(fn["Environment"]["Variables"]["SOURCES"])
    if (cfg["archive"], cfg["distribution"], cfg["site"], cfg["project"][0]) != (
            bucket, dist["Id"], outputs["bucket"], prefix):
        raise ValueError("collector mismatch")
    s3 = client("s3")
    if s3.get_bucket_versioning(Bucket=bucket, ExpectedBucketOwner=account)["Status"] != "Enabled":
        raise ValueError("versioning disabled")
    try:
        lifecycle = s3.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") != "NoSuchLifecycleConfiguration":
            raise
        lifecycle = []
    logs = client("logs")
    groups = []
    for group in cfg["groups"]:
        item = next(g for g in logs.describe_log_groups(logGroupNamePrefix=group)["logGroups"]
                    if g["logGroupName"] == group)
        groups.append(item)
        cfg["groups"][group] = str(datetime.fromtimestamp(item["creationTime"]/1000, UTC).date())
    resources = sorted(r["ResourceARN"] for page in client("resourcegroupstaggingapi")
                       .get_paginator("get_resources").paginate(
                            TagFilters=[dict(Key="project", Values=cfg["project"])])
                       for r in page["ResourceTagMappingList"])
    cfg["instances"] = [r.split("/")[-1] for r in resources if ":instance/" in r]
    allocation = client("ce").list_cost_allocation_tags(TagKeys=["project", TAG])["CostAllocationTags"]
    delivery = [r for page in logs.get_paginator("describe_deliveries").paginate()
                for r in page["deliveries"] if r["deliverySourceName"] == prefix + "-access"]
    return cfg, dict(groups=groups, resources=resources, versioning="Enabled",
                     lifecycle=lifecycle, allocation=allocation, delivery=delivery)


def recover(store, manifest, target):
    if not manifest.startswith("manifests/"):
        raise ValueError("manifest key required")
    record, = store.read(manifest)
    target.mkdir(mode=0o700, exist_ok=False)
    for i, ref in enumerate(record["objects"]):
        result = store.s3.get_object(Bucket=store.bucket, Key=ref["key"], VersionId=ref["version"])
        data = result["Body"].read()
        if digest(data) != ref["sha256"]:
            raise ValueError("checksum mismatch")
        (target / f"{i}.jsonl.gz").write_bytes(data)
    (target / "manifest.json").write_text(json.dumps(record))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("outputs", type=argparse.FileType())
    parser.add_argument("destination", type=Path)
    parser.add_argument("--recover", metavar="MANIFEST")
    parser.add_argument("--archive-inventory", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    outputs = {k: v["value"] for k, v in json.load(args.outputs).items()}
    store = Archive(client("s3"), outputs["logs_bucket"])
    if args.recover:
        recover(store, args.recover, args.destination)
        return
    started = stamp()
    cfg, audit = inventory(outputs)
    args.destination.mkdir(mode=0o700, exist_ok=False)
    (args.destination / "config.json").write_text(json.dumps(cfg))
    safe = json.loads(json.dumps(audit, default=str))
    (args.destination / "inventory.json").write_text(json.dumps(safe))
    if args.archive_inventory:
        store.save("inventory/operator/" + started[:10], [dict(mapping=cfg, **safe)], started)


if __name__ == "__main__":
    main()
