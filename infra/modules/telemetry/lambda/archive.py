"""Immutable gzip JSONL. Only manifests commit data, never an object listing alone."""
import base64
import gzip
import hashlib
import json
from datetime import datetime, UTC


def encode(row):
    return json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stamp():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def unpack(data):
    for line in gzip.decompress(data).splitlines():
        row = json.loads(line)
        if row.get("schema") != 1:
            raise ValueError("unsupported archive schema")
        yield row


class Archive:
    def __init__(self, s3, bucket):
        self.s3 = s3
        self.bucket = bucket

    def keys(self, prefix):
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            yield from (x["Key"] for x in page.get("Contents", []))

    def read(self, key, version=None):
        kwargs = {"VersionId": version} if version else {}
        response = self.s3.get_object(Bucket=self.bucket, Key=key, **kwargs)
        data = response["Body"].read()
        if digest(data) != key.split("/")[-1].split(".")[0]:
            raise ValueError("archive checksum mismatch")
        return list(unpack(data))

    def put(self, prefix, rows):
        body = gzip.compress(b"".join(encode(dict(row, schema=1)) + b"\n" for row in rows),
                             compresslevel=6, mtime=0)
        # Normalize the gzip OS byte across Python releases.
        body = body[:9] + b"\xff" + body[10:]
        sha = digest(body)
        key = prefix + "/" + sha + ".jsonl.gz"
        checksum = base64.b64encode(bytes.fromhex(sha)).decode()
        args = dict(Bucket=self.bucket, Key=key)
        try:
            self.s3.put_object(**args, Body=body, IfNoneMatch="*", ChecksumSHA256=checksum,
                               ContentType="application/x-ndjson", ContentEncoding="gzip")
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") != "PreconditionFailed":
                raise
        head = self.s3.head_object(**args, ChecksumMode="ENABLED")
        version = head.get("VersionId")
        if not version or version == "null" or head.get("ChecksumSHA256") != checksum:
            raise ValueError("unverified archive write")
        return dict(key=key, version=version, sha256=sha, count=len(rows))

    def latest(self, partition):
        key = max(self.keys("manifests/" + partition + "/"), default=None)
        if key:
            record, = self.read(key)
            return dict(record, manifest=key)

    def rows(self, record):
        for ref in record["objects"]:
            if ref["sha256"] != ref["key"].split("/")[-1].split(".")[0]:
                raise ValueError("invalid reference")
            yield from self.read(ref["key"], ref["version"])

    def commit(self, partition, refs, started, **meta):
        prior = self.latest(partition)
        if prior and prior["objects"] == refs and encode(prior["metadata"]) == encode(meta):
            return prior
        if prior and prior["started"] > started:
            raise RuntimeError("newer snapshot already committed")
        record = dict(partition=partition, started=started, collected=stamp(), objects=refs, metadata=meta)
        manifest = self.put("manifests/" + partition + "/" + started, [record])
        return dict(record, manifest=manifest["key"])

    def save(self, partition, rows, started, **meta):
        return self.commit(partition, [self.put(partition, rows)], started, **meta)
